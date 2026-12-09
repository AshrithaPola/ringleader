import asyncio
import json

import pytest
from loguru import logger
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    ErrorFrame,
    Frame,
    InterruptionFrame,
    LLMTextFrame,
    TranscriptionFrame,
    TTSAudioRawFrame,
)
from pipecat.observers.base_observer import FramePushed
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from prometheus_client import REGISTRY

from voice_runtime.observability import TurnLatencyObserver, configure_logging

MS = 1_000_000  # pipeline clock is in ns
DEPLOYMENT = "test-deployment"
SRC, DST = FrameProcessor(name="AnthropicLLMService#3"), FrameProcessor()


def _push(obs: TurnLatencyObserver, frame: Frame, at_ms: float, first_push: bool = True) -> None:
    data = FramePushed(SRC, DST, frame, FrameDirection.DOWNSTREAM, int(at_ms * MS), first_push)
    asyncio.run(obs.on_push_frame(data))


def _transcript(text: str = "what are your hours") -> TranscriptionFrame:
    return TranscriptionFrame(text, "caller", "2026-10-30T19:45:00Z")


def _audio() -> TTSAudioRawFrame:
    return TTSAudioRawFrame(audio=b"\0\0", sample_rate=16000, num_channels=1)


def _sample(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, {"deployment": DEPLOYMENT, **labels}) or 0.0


def _turn(obs: TurnLatencyObserver, start: float) -> None:
    _push(obs, _transcript(), start)
    _push(obs, LLMTextFrame("We're"), start + 300)
    _push(obs, _audio(), start + 450)
    _push(obs, BotStartedSpeakingFrame(), start + 520)


def test_stage_latencies() -> None:
    obs = TurnLatencyObserver(DEPLOYMENT)
    before = _sample("ringleader_turn_latency_seconds_count", stage="ttfa")
    _turn(obs, start=1000)
    [t] = obs.completed
    assert t.turn_id == 1
    assert t.stages_ms() == {"llm_ttft": 300, "tts_ttfb": 150, "ttfa": 520}
    assert _sample("ringleader_turn_latency_seconds_count", stage="ttfa") == before + 1


def test_last_transcript_piece_is_the_start() -> None:
    obs = TurnLatencyObserver(DEPLOYMENT)
    _push(obs, _transcript("what are"), 900)
    _turn(obs, start=1000)
    assert obs.completed[0].stages_ms()["ttfa"] == 520


def test_repeated_pushes_of_a_frame_are_ignored() -> None:
    obs = TurnLatencyObserver(DEPLOYMENT)
    _push(obs, _transcript(), 0)
    _push(obs, LLMTextFrame("We're"), 300)
    _push(obs, LLMTextFrame("We're"), 900, first_push=False)  # same frame, next hop
    _push(obs, _audio(), 450)
    _push(obs, BotStartedSpeakingFrame(), 520)
    assert obs.completed[0].stages_ms()["llm_ttft"] == 300


def test_interrupted_reply_is_not_counted() -> None:
    obs = TurnLatencyObserver(DEPLOYMENT)
    _push(obs, _transcript(), 0)
    _push(obs, LLMTextFrame("We're"), 300)
    _push(obs, InterruptionFrame(), 350)
    _push(obs, _audio(), 450)
    _push(obs, BotStartedSpeakingFrame(), 520)
    assert obs.completed == []
    _turn(obs, start=2000)  # the next full turn still counts, numbered 1
    assert [t.turn_id for t in obs.completed] == [1]


def test_greeting_is_not_a_turn() -> None:
    obs = TurnLatencyObserver(DEPLOYMENT)
    _push(obs, _audio(), 10)
    _push(obs, BotStartedSpeakingFrame(), 20)
    assert obs.completed == []


def test_errors_counted_by_service(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging()
    obs = TurnLatencyObserver(DEPLOYMENT)
    before = _sample("ringleader_errors_total", source="AnthropicLLMService")
    with logger.contextualize(call_id="c1"):
        _push(obs, ErrorFrame("timeout"), 0)
    assert _sample("ringleader_errors_total", source="AnthropicLLMService") == before + 1
    line = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert line["call_id"] == "c1"
    assert line["level"] == "ERROR"
    assert line["source"] == "AnthropicLLMService"


def test_loki_sink_accepts_only_http_urls() -> None:
    import pytest

    from voice_runtime.observability import LokiSink

    for bad in ("file:///etc/passwd", "ftp://loki:3100", "loki:3100"):
        with pytest.raises(ValueError, match="http"):
            LokiSink(bad)
    LokiSink("https://loki.example.com")  # accepted


def test_each_process_labels_its_loki_stream_and_lines_carry_the_trace_id(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The post-call worker logs as itself (D65); a line inside a span names its trace."""
    from opentelemetry.sdk.trace import TracerProvider

    from voice_runtime.observability import LokiSink

    sent: list[str] = []
    real_add = logger.add
    sinks: list[LokiSink] = []

    def add(sink: object, **kw: object) -> int:
        if isinstance(sink, LokiSink):
            sinks.append(sink)
            sink.pusher.put = sent.append  # type: ignore[method-assign]
        return real_add(sink, **kw)  # type: ignore[call-overload,no-any-return]

    logger.add = add  # type: ignore[method-assign]
    try:
        configure_logging("INFO", "http://loki.test:3100", "postcall-worker")
    finally:
        logger.add = real_add  # type: ignore[method-assign]
    [sink] = sinks
    assert sink.pusher.service == "postcall-worker"
    tracer = TracerProvider().get_tracer("test")
    with tracer.start_as_current_span("activity redact") as span:
        logger.info("redacted", turns=4)
    line = json.loads(sent[-1])
    assert line["msg"] == "redacted" and line["turns"] == 4
    assert line["trace_id"] == format(span.get_span_context().trace_id, "032x")
    configure_logging()


def test_stdlib_records_come_out_as_the_same_json_lines(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Temporal's SDK logs through `logging`: the post-call worker routes it to loguru (D65)."""
    import logging

    root = logging.getLogger()
    before = (list(root.handlers), root.level)
    try:
        configure_logging("INFO", stdlib=True)
        logging.getLogger("temporalio.activity").warning("Completing activity as failed")
        logging.getLogger("temporalio.activity").debug("dropped: below INFO")
        lines = [json.loads(s) for s in capsys.readouterr().out.strip().splitlines()]
        assert [(x["logger"], x["level"], x["msg"]) for x in lines] == [
            ("temporalio.activity", "WARNING", "Completing activity as failed")
        ]
    finally:
        root.handlers[:] = before[0]
        root.setLevel(before[1])
        configure_logging()
