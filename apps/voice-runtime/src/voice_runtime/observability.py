"""JSON logs, per-turn latency and Prometheus metrics.

A turn is timed from the caller's final transcript (Flux commits it with the end of turn)
to the moment Ava's audio starts playing:

    stt_final -> llm_first_token -> tts_first_byte -> first_audio

It excludes the time Flux spends deciding the turn is over and any phone/network delay, so it
is the part of the wait this service controls, not everything the caller hears.
"""

import json
import logging
import sys
from dataclasses import dataclass
from typing import Any

from loguru import logger
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    ErrorFrame,
    InterruptionFrame,
    LLMTextFrame,
    TranscriptionFrame,
    TTSAudioRawFrame,
    UserStartedSpeakingFrame,
)
from pipecat.observers.base_observer import BaseObserver, FramePushed
from prometheus_client import Counter, Gauge, Histogram

from postcall_models.loki import LokiPusher
from voice_runtime.tracing import current_ids

TURN_LATENCY = Histogram(
    "ringleader_turn_latency_seconds",
    "Per-turn latency by stage; stage=ttfa is final transcript to first audio.",
    ["deployment", "stage"],
    buckets=(0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.8, 1.0, 1.25, 1.5, 2.0, 3.0, 5.0),
)
ACTIVE_CALLS = Gauge("ringleader_active_calls", "Calls in progress.", ["deployment"])
CALLS = Counter("ringleader_calls_total", "Calls started.", ["deployment"])
ERRORS = Counter("ringleader_errors_total", "Pipeline errors by source.", ["deployment", "source"])
TOOL_CALLS = Counter(
    "ringleader_tool_calls_total",
    "Gateway tool calls by outcome (ok, or the error code).",
    ["deployment", "tool", "outcome"],
)
GUARDRAIL = Counter(
    "ringleader_guardrail_checks_total",
    "Output guardrail checks (D39): verdict pass|rewrite; kind none|action|knowledge|"
    "instructions|time, or reasoning_leak|repeated_question (one per reply, D68).",
    ["deployment", "verdict", "kind"],
)
LLM_REQUESTS = Counter(
    "ringleader_llm_requests_total",
    "LLM replies by provider and outcome: ok, timeout, server_error, rate_limited, other.",
    ["deployment", "provider", "outcome"],
)
LLM_FIRST_TOKEN = Histogram(
    "ringleader_llm_first_token_seconds",
    "Time from a reply's start to its first token, per provider.",
    ["deployment", "provider"],
    buckets=(0.2, 0.4, 0.6, 0.8, 1.0, 1.5, 2.0, 3.0, 5.0),
)
LLM_FAILOVERS = Counter(
    "ringleader_llm_failovers_total",
    "Switches between LLMs: reason timeout|server_error|rate_limited (a failure) or breaker|recovered (per turn).",
    ["deployment", "from_provider", "to_provider", "reason"],
)
LLM_BREAKER = Gauge(
    "ringleader_llm_breaker_state",
    "Circuit breaker per LLM provider and model: 0 closed, 1 half-open, 2 open.",
    ["provider", "model"],
)
PREFETCH = Counter(
    "ringleader_prefetch_total",
    "Caller-number lookups (D41): matched|no_match|timeout|error at call start; then "
    "used|other_person|late|unused at verification.",
    ["deployment", "outcome"],
)
TOOL_LATENCY = Histogram(
    "ringleader_tool_latency_seconds",
    "Gateway tool calls, as the runtime waits for them (retries included), per tool.",
    ["deployment", "tool"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
)
DRAINING = Gauge("ringleader_draining", "1 while this instance drains calls before exiting (D44).")
TRANSFERS = Counter(
    "ringleader_transfers_total",
    "Calls handed to a person: kind warm|cold, outcome started|connected|fallback|caller_gone|failed.",
    ["deployment", "kind", "outcome"],
)


def log_line(message: Any) -> dict[str, Any]:
    r = message.record
    line = {
        "ts": r["time"].isoformat(),
        "level": r["level"].name,
        "logger": r["name"],
        "msg": r["message"],
        **r["extra"],  # call_id from logger.contextualize; turn_id etc. from bind/kwargs
        **current_ids(),  # trace_id/span_id, so a log line links to its trace (D27)
    }
    if r["exception"]:
        line["exception"] = repr(r["exception"].value)
    return line


def _json_sink(message: Any) -> None:
    sys.stdout.write(json.dumps(log_line(message), default=str) + "\n")
    sys.stdout.flush()  # piped stdout is block-buffered; logs must not lag or die with a crash


class LokiSink:
    """Pushes the JSON log lines to Loki in small batches from a background thread (D27, D65),
    labelled with the process's service. Best effort: a slow or down Loki drops lines (stdout
    still has them), never blocks a call."""

    def __init__(self, url: str, service: str = "voice-runtime", max_queue: int = 10_000) -> None:
        self.pusher = LokiPusher(url, service, max_queue)  # refuses a non-http(s) URL

    def __call__(self, message: Any) -> None:
        self.pusher.put(json.dumps(log_line(message), default=str))


class _ToLoguru(logging.Handler):
    """Stdlib `logging` records (Temporal's SDK, uvicorn) into loguru, so they come out as the
    same JSON lines, with the trace id, and reach Loki too."""

    def emit(self, record: logging.LogRecord) -> None:
        level: str | int = record.levelname
        if level not in ("TRACE", "DEBUG", "INFO", "SUCCESS", "WARNING", "ERROR", "CRITICAL"):
            level = record.levelno

        def named(r: Any) -> None:  # the stdlib logger's name, not this module's
            r["name"] = record.name

        logger.patch(named).opt(exception=record.exc_info).log(level, record.getMessage())


def configure_logging(
    level: str = "INFO",
    loki_url: str | None = None,
    service: str = "voice-runtime",
    *,
    stdlib: bool = False,
) -> None:
    """JSON lines on stdout and, with a LOKI_URL, to Loki labelled `service` (D27, D65). Every
    line logged inside a span carries its trace_id, so Grafana links it to the trace.
    `stdlib`: also route `logging` records through loguru (the post-call processes, where
    Temporal's SDK and uvicorn log that way)."""
    # DEBUG in Pipecat logs transcripts and prompts (PHI), so keep production at INFO.
    logger.remove()
    logger.add(_json_sink, level=level)
    if loki_url:
        logger.add(LokiSink(loki_url, service), level=level)
    if stdlib:
        logging.basicConfig(handlers=[_ToLoguru()], level=level, force=True)


@dataclass
class TurnTiming:
    turn_id: int
    stt_final: int  # pipeline clock, ns
    llm_first_token: int
    tts_first_byte: int
    first_audio: int

    def stages_ms(self) -> dict[str, float]:
        ms = 1e6
        return {
            "llm_ttft": (self.llm_first_token - self.stt_final) / ms,
            "tts_ttfb": (self.tts_first_byte - self.llm_first_token) / ms,
            "ttfa": (self.first_audio - self.stt_final) / ms,
        }


class TurnLatencyObserver(BaseObserver):
    """Times each caller turn and records it as a log line and histogram samples."""

    def __init__(self, deployment_id: str) -> None:
        super().__init__()
        self._deployment = deployment_id
        self._turn_id = 0
        self.completed: list[TurnTiming] = []
        self._reset()

    def _reset(self) -> None:
        self._stt_final: int | None = None
        self._llm_first: int | None = None
        self._tts_first: int | None = None

    async def on_push_frame(self, data: FramePushed) -> None:
        if not data.first_push:
            return
        frame, ts = data.frame, data.timestamp
        if isinstance(frame, ErrorFrame):
            source = data.source.name.split("#")[0]
            ERRORS.labels(self._deployment, source).inc()
            logger.error("pipeline error", source=source, error=frame.error, fatal=frame.fatal)
        elif isinstance(frame, UserStartedSpeakingFrame | InterruptionFrame):
            self._reset()  # the caller kept talking; this reply was abandoned
        elif isinstance(frame, TranscriptionFrame) and self._llm_first is None:
            self._stt_final = ts  # Flux can finalize in pieces; the last one counts
        elif isinstance(frame, LLMTextFrame):
            if self._stt_final is not None and self._llm_first is None:
                self._llm_first = ts
        elif isinstance(frame, TTSAudioRawFrame):
            if self._llm_first is not None and self._tts_first is None:
                self._tts_first = ts
        elif isinstance(frame, BotStartedSpeakingFrame):
            # Timestamps can be 0 at pipeline start, so compare with None, never truthiness.
            s, llm, tts = self._stt_final, self._llm_first, self._tts_first
            if s is not None and llm is not None and tts is not None:
                self._turn_id += 1
                self._record(TurnTiming(self._turn_id, s, llm, tts, ts))
            self._reset()

    def _record(self, t: TurnTiming) -> None:
        self.completed.append(t)
        stages = t.stages_ms()
        for stage, ms in stages.items():
            TURN_LATENCY.labels(self._deployment, stage).observe(ms / 1000)
        logger.info(
            "turn timing", turn_id=t.turn_id, **{f"{k}_ms": round(v) for k, v in stages.items()}
        )
