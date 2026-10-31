"""JSON logs, per-turn latency and Prometheus metrics.

A turn is timed from the caller's final transcript (Flux commits it with the end of turn)
to the moment Ava's audio starts playing:

    stt_final -> llm_first_token -> tts_first_byte -> first_audio

It excludes the time Flux spends deciding the turn is over and any phone/network delay, so it
is the part of the wait this service controls, not everything the caller hears.
"""

import json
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

METRICS_PORT = 8000  # infra/prometheus/prometheus.yml scrapes host.docker.internal:8000

TURN_LATENCY = Histogram(
    "ringleader_turn_latency_seconds",
    "Per-turn latency by stage; stage=ttfa is final transcript to first audio.",
    ["deployment", "stage"],
    buckets=(0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.8, 1.0, 1.25, 1.5, 2.0, 3.0, 5.0),
)
ACTIVE_CALLS = Gauge("ringleader_active_calls", "Calls in progress.", ["deployment"])
CALLS = Counter("ringleader_calls_total", "Calls started.", ["deployment"])
ERRORS = Counter("ringleader_errors_total", "Pipeline errors by source.", ["deployment", "source"])


def _json_sink(message: Any) -> None:
    r = message.record
    line = {
        "ts": r["time"].isoformat(),
        "level": r["level"].name,
        "logger": r["name"],
        "msg": r["message"],
        **r["extra"],  # call_id from logger.contextualize; turn_id etc. from bind/kwargs
    }
    if r["exception"]:
        line["exception"] = repr(r["exception"].value)
    sys.stdout.write(json.dumps(line, default=str) + "\n")
    sys.stdout.flush()  # piped stdout is block-buffered; logs must not lag or die with a crash


def configure_logging(level: str = "INFO") -> None:
    # DEBUG in Pipecat logs transcripts and prompts (PHI), so keep production at INFO.
    logger.remove()
    logger.add(_json_sink, level=level)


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
