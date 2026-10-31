import asyncio
from pathlib import Path

import pytest
from pipecat.frames.frames import (
    EndFrame,
    ErrorFrame,
    Frame,
    TranscriptionFrame,
    TTSAudioRawFrame,
    TTSSpeakFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineWorker
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.workers.runner import WorkerRunner

from voice_runtime.config import Deployment, load_deployment
from voice_runtime.failures import APOLOGY, CALL_BACK, ProviderFailureHandler, fallback_message
from voice_runtime.pipeline import build_services

CLINIC = Path(__file__).parents[3] / "deployments" / "clinic-demo" / "deployment.yaml"
HANDOFF = "I'll connect you with our front desk team now. Please stay on the line."


@pytest.fixture
def clinic() -> Deployment:
    return load_deployment(CLINIC)


class Stage(FrameProcessor):
    """Stand-in for STT/LLM/TTS: fails on a transcript if told to; a TTS stage speaks text."""

    def __init__(self, name: str, *, fails: bool = False, speaks: bool = False) -> None:
        super().__init__(name=name)
        self.fails, self.speaks = fails, speaks

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if self.fails and isinstance(frame, TranscriptionFrame):
            await self.push_error(f"{self.name} unavailable")
        elif self.speaks and isinstance(frame, TTSSpeakFrame):
            await self.push_frame(TTSAudioRawFrame(frame.text.encode(), 24000, 1))
        else:
            await self.push_frame(frame, direction)


class Sink(FrameProcessor):
    def __init__(self) -> None:
        super().__init__()
        self.audio = b""

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, TTSAudioRawFrame):
            self.audio += frame.audio
        await self.push_frame(frame, direction)


def _call(clinic: Deployment, failing: str, fallback_audio: bytes | None = None) -> bytes:
    """Run one call where `failing` breaks on the caller's first words; return what was played."""
    stt = Stage("stt", fails=failing == "stt")
    llm = Stage("llm", fails=failing == "llm")
    tts = Stage("tts", fails=failing == "tts", speaks=failing != "tts")
    sink = Sink()
    worker = PipelineWorker(Pipeline([stt, llm, tts, sink]), idle_timeout_secs=None)
    failures = ProviderFailureHandler(worker, clinic, stt=stt, llm=llm, tts=tts)
    failures.fallback_audio = fallback_audio
    worker.add_event_handler("on_pipeline_error", failures.on_pipeline_error)

    async def run() -> None:
        await worker.queue_frame(TranscriptionFrame("I need an appointment", "caller", "t"))
        # Finishing at all proves the handler's EndFrame ended the call.
        runner = WorkerRunner(handle_sigint=False)
        await runner.add_workers(worker)
        await asyncio.wait_for(runner.run(), timeout=10)

    asyncio.run(run())
    return sink.audio


@pytest.mark.parametrize("failing", ["stt", "llm"])
def test_stt_or_llm_failure_speaks_apology_and_ends_call(clinic: Deployment, failing: str) -> None:
    assert _call(clinic, failing).decode() == f"{APOLOGY} {HANDOFF}"


def test_tts_failure_plays_prerendered_audio(clinic: Deployment) -> None:
    clip = bytes(range(256)) * 40  # several 20 ms chunks
    assert _call(clinic, "tts", fallback_audio=clip) == clip


class FakeWorker:
    def __init__(self) -> None:
        self.queued: list[Frame] = []

    async def queue_frames(self, frames: list[Frame]) -> None:
        self.queued += frames


def _handler(clinic: Deployment) -> tuple[ProviderFailureHandler, FakeWorker, list[FrameProcessor]]:
    worker = FakeWorker()
    stt, llm, tts = FrameProcessor(), FrameProcessor(), FrameProcessor()
    handler = ProviderFailureHandler(worker, clinic, stt=stt, llm=llm, tts=tts)  # type: ignore[arg-type]
    return handler, worker, [stt, llm, tts]


def test_only_the_first_failure_escalates(clinic: Deployment) -> None:
    handler, worker, (_, llm, _) = _handler(clinic)
    asyncio.run(handler.on_pipeline_error(None, ErrorFrame("500", processor=llm)))
    asyncio.run(handler.on_llm_timeout(None))
    assert [type(f) for f in worker.queued] == [TTSSpeakFrame, EndFrame]


def test_non_provider_errors_are_ignored(clinic: Deployment) -> None:
    handler, worker, _ = _handler(clinic)
    asyncio.run(handler.on_pipeline_error(None, ErrorFrame("x", processor=FrameProcessor())))
    assert worker.queued == []


def test_llm_timeout_event_escalates(clinic: Deployment) -> None:
    handler, worker, _ = _handler(clinic)
    asyncio.run(handler.on_llm_timeout(None))
    assert isinstance(worker.queued[0], TTSSpeakFrame)


def test_no_transfer_promise_when_provider_failure_trigger_off(clinic: Deployment) -> None:
    triggers = clinic.escalation.triggers.model_copy(update={"provider_failure": False})
    off = clinic.model_copy(
        update={"escalation": clinic.escalation.model_copy(update={"triggers": triggers})}
    )
    assert fallback_message(off) == f"{APOLOGY} {CALL_BACK}"


def test_llm_client_fails_fast(clinic: Deployment) -> None:
    _, llm, _ = build_services(clinic, {"DEEPGRAM_API_KEY": "x", "ANTHROPIC_API_KEY": "y"})
    assert llm._client.timeout == clinic.latency_budget.provider_timeout_ms / 1000
    assert llm._client.max_retries == 0
