import asyncio
from collections.abc import Callable
from pathlib import Path

import pytest
from fakes import on_anthropic
from pipecat.frames.frames import (
    ErrorFrame,
    Frame,
    LLMFullResponseStartFrame,
    LLMMessagesAppendFrame,
    LLMRunFrame,
    LLMTextFrame,
    TranscriptionFrame,
    TTSAudioRawFrame,
    TTSSpeakFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
)
from pipecat.observers.base_observer import FramePushed
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineWorker
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.workers.runner import WorkerRunner

from voice_runtime import failures
from voice_runtime.config import Deployment, load_deployment
from voice_runtime.failures import (
    APOLOGY,
    CALL_BACK,
    FILLER,
    REPEAT,
    ProviderFailureHandler,
    Transfer,
    fallback_message,
    handoff_line,
)
from voice_runtime.pipeline import build_services, without_fallback

CLINIC = Path(__file__).parents[3] / "deployments" / "clinic-demo" / "deployment.yaml"
HANDOFF = "I'll connect you with our front desk team now. Please stay on the line."
ANSWER = "We're open 9 to noon on Saturday."
SORRY = f"{APOLOGY} {CALL_BACK}"  # no transfer possible, so no promise of one
TRANSFER_LINE = f"{APOLOGY} {HANDOFF}"


@pytest.fixture
def clinic() -> Deployment:
    d = load_deployment(CLINIC)
    budget = d.latency_budget.model_copy(update={"provider_timeout_ms": 500})  # fast stall tests
    return d.model_copy(update={"latency_budget": budget})


class Stage(FrameProcessor):
    """Stand-in for STT/LLM/TTS.

    fails: push an error for the next `fails` caller transcripts or retries.
    permanent: the failure leaves the service unusable (bad key, unknown model).
    llm: answers a retry (LLMRunFrame) with ANSWER; with `delay`, also answers (or, while it
        still `fails`, fails) the caller's transcript after `delay` seconds.
    tts: speaks TTSSpeakFrame/LLMTextFrame text as audio, or swallows it if `stalls`.
    """

    def __init__(
        self,
        name: str,
        *,
        fails: int = 0,
        permanent: bool = False,
        llm: bool = False,
        tts: bool = False,
        stalls: bool = False,
        delay: float | None = None,
    ) -> None:
        super().__init__(name=name)
        self.fails, self.permanent, self.stalls, self.delay = fails, permanent, stalls, delay
        self.llm, self.tts = llm, tts
        self.handler: ProviderFailureHandler | None = None
        self.last_message_at: float | None = None
        self.audio_sent_s_ago: float | None = None  # like WatchedFluxSTT's
        self.reconnects = 0

    async def reconnect(self) -> bool:
        self.reconnects += 1
        return True

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        answers = isinstance(frame, LLMRunFrame) or (
            isinstance(frame, TranscriptionFrame) and self.delay is not None
        )
        if self.llm and answers:
            await self.push_frame(LLMFullResponseStartFrame())
            await asyncio.sleep(self.delay or 0)  # like a real LLM, holds its queue meanwhile
        if isinstance(frame, TranscriptionFrame | LLMRunFrame) and self.fails:
            self.fails -= 1
            if self.permanent:
                await self.set_usable(False)
            await self.push_error(f"{self.name} unavailable")
        elif self.llm and answers:
            await self.push_frame(LLMTextFrame(ANSWER))
        elif self.tts and isinstance(frame, TTSSpeakFrame | LLMTextFrame):
            if self.handler:
                self.handler.tts_text_sent()
            if not self.stalls:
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


def _call(
    clinic: Deployment,
    *,
    stt: Stage | None = None,
    llm: Stage | None = None,
    tts: Stage | None = None,
    fallback_audio: bytes | None = None,
    hang_up_after: str | None = None,
    transfer: Transfer | None = None,
    on_handler: Callable[[ProviderFailureHandler], None] | None = None,
) -> tuple[str, bool]:
    """One call where the caller asks one question. Returns (audio played, escalated).

    A failing call must end itself (that proves no dead air); a healthy one is hung up by the
    test once `hang_up_after` has been played.
    """
    stt = stt or Stage("stt")
    llm = llm or Stage("llm", llm=True)
    tts = tts or Stage("tts", tts=True)
    sink = Sink()
    worker = PipelineWorker(Pipeline([stt, llm, tts, sink]), idle_timeout_secs=None)
    handler = ProviderFailureHandler(
        worker, clinic, stt=stt, llm=llm, tts=tts, output=sink, transfer=transfer
    )
    if on_handler:
        on_handler(handler)
    handler.fallback_audio = fallback_audio
    tts.handler = handler
    worker.add_observer(handler)
    worker.add_event_handler("on_pipeline_error", handler.on_pipeline_error)

    async def caller_hangs_up() -> None:
        assert hang_up_after
        while hang_up_after.encode() not in sink.audio:
            await asyncio.sleep(0.01)
        await worker.cancel()

    async def run() -> None:
        handler.start()
        await worker.queue_frame(TranscriptionFrame("What are your Saturday hours?", "caller", "t"))
        runner = WorkerRunner(handle_sigint=False)
        await runner.add_workers(worker)
        waits = [runner.run()] + ([caller_hangs_up()] if hang_up_after else [])
        await asyncio.wait_for(asyncio.gather(*waits), timeout=10)
        handler.stop()

    asyncio.run(run())
    return sink.audio.decode(errors="replace"), handler.escalated


def test_transient_llm_failure_says_filler_and_retries(clinic: Deployment) -> None:
    played, escalated = _call(clinic, llm=Stage("llm", fails=1, llm=True), hang_up_after=ANSWER)
    assert played == f"{FILLER}{ANSWER}"
    assert not escalated


def test_slow_llm_gets_filler_while_waiting(clinic: Deployment) -> None:
    # Budget 0.5 s: filler after ~0.19 s, the answer at 0.35 s, within the budget.
    llm = Stage("llm", llm=True, delay=0.35)
    assert _call(clinic, llm=llm, hang_up_after=ANSWER) == (f"{FILLER}{ANSWER}", False)


def test_late_llm_failure_escalates_without_retry(clinic: Deployment) -> None:
    # Failing 0.35 s in leaves under half the budget, so no retry: filler, then apology.
    llm = Stage("llm", llm=True, fails=1, delay=0.35)
    assert _call(clinic, llm=llm) == (f"{FILLER}{SORRY}", True)


def test_llm_failing_twice_escalates_after_filler(clinic: Deployment) -> None:
    assert _call(clinic, llm=Stage("llm", fails=2, llm=True)) == (f"{FILLER}{SORRY}", True)


def test_permanent_llm_failure_escalates_without_retry(clinic: Deployment) -> None:
    assert _call(clinic, llm=Stage("llm", fails=1, permanent=True)) == (SORRY, True)


def test_stt_failure_asks_caller_to_repeat_and_reconnects(clinic: Deployment) -> None:
    stt = Stage("stt", fails=1)
    assert _call(clinic, stt=stt, hang_up_after=REPEAT) == (REPEAT, False)
    assert stt.reconnects == 1


def test_stt_failing_again_escalates(clinic: Deployment) -> None:
    # An error, a repeat request, then Flux never speaks again: the watchdog escalates.
    stt = Stage("stt", fails=1)
    stt.last_message_at = 0.0
    assert _call(clinic, stt=stt) == (f"{REPEAT}{SORRY}", True)


def test_tts_failure_plays_prerendered_clip(clinic: Deployment) -> None:
    clip = "pre-rendered apology " * 50
    tts = Stage("tts", fails=1, tts=True)
    assert _call(clinic, tts=tts, fallback_audio=clip.encode()) == (clip, True)


def test_tts_stall_plays_prerendered_clip(clinic: Deployment) -> None:
    # The LLM's first attempt fails, so the filler is the first text the TTS gets; it swallows
    # it and never answers. The watchdog must notice and play the clip.
    clip = "pre-rendered apology " * 50
    llm = Stage("llm", fails=1, llm=True)
    tts = Stage("tts", tts=True, stalls=True)
    assert _call(clinic, llm=llm, tts=tts, fallback_audio=clip.encode()) == (clip, True)


def test_stt_stall_asks_to_repeat_then_escalates(clinic: Deployment) -> None:
    stt = Stage("stt")
    stt.last_message_at = 0.0  # Flux spoke once, long ago (monotonic clock), then went quiet
    assert _call(clinic, stt=stt) == (f"{REPEAT}{SORRY}", True)
    assert stt.reconnects == 1


# -- unit level ------------------------------------------------------------------------------


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def _handler(clinic: Deployment) -> tuple[ProviderFailureHandler, Stage, Stage, Clock]:
    clock = Clock()
    stt, tts = Stage("stt"), Stage("tts", tts=True)
    handler = ProviderFailureHandler(
        None,  # type: ignore[arg-type]  # these checks never touch the worker
        clinic,
        stt=stt,
        llm=Stage("llm"),
        tts=tts,
        output=FrameProcessor(),
        clock=clock,
    )
    return handler, stt, tts, clock


def _frame(handler: ProviderFailureHandler, frame: Frame) -> None:
    src = FrameProcessor()
    asyncio.run(handler.on_push_frame(FramePushed(src, src, frame, FrameDirection.DOWNSTREAM, 0)))


def test_stt_watchdog_is_strict_mid_turn(clinic: Deployment) -> None:
    handler, stt, _, clock = _handler(clinic)  # timeout 0.5 s
    assert handler.stalled(clock.now) is None  # Flux hasn't said anything yet
    _frame(handler, UserStartedSpeakingFrame())
    stt.last_message_at = clock.now
    clock.now += 0.4
    assert handler.stalled(clock.now) is None
    clock.now += 0.2
    assert handler.stalled(clock.now) is stt


def test_stt_watchdog_tolerates_quiet_flux_between_turns(clinic: Deployment) -> None:
    # Healthy Flux goes quiet for seconds between turns, so idle allows 3x the timeout.
    handler, stt, _, clock = _handler(clinic)
    _frame(handler, UserStartedSpeakingFrame())
    _frame(handler, UserStoppedSpeakingFrame())
    stt.last_message_at = clock.now
    clock.now += 1.4
    assert handler.stalled(clock.now) is None
    clock.now += 0.2
    assert handler.stalled(clock.now) is stt


def test_a_line_with_no_caller_audio_is_a_silence_not_a_provider_stall(clinic: Deployment) -> None:
    """Live 2026-12-09: each eval call ended with "provider failure; escalating" once the
    scripted caller stopped sending audio. Quiet Flux with no audio sent is the line's silence
    (D77); with audio flowing it is still a stall."""
    handler, stt, _, clock = _handler(clinic)
    stt.last_message_at = clock.now
    clock.now += 1.6  # past the idle limit (3 x 0.5 s)
    stt.audio_sent_s_ago = 1.6  # nothing sent since Flux last spoke
    assert handler.stalled(clock.now) is None
    stt.audio_sent_s_ago = 0.02  # audio flowing, Flux silent: a real stall
    assert handler.stalled(clock.now) is stt


def test_tts_watchdog_cleared_by_audio(clinic: Deployment) -> None:
    handler, _, tts, clock = _handler(clinic)
    handler.tts_text_sent()
    clock.now += 0.4
    audio = TTSAudioRawFrame(b"\0\0", 24000, 1)
    asyncio.run(handler.on_push_frame(FramePushed(tts, tts, audio, FrameDirection.DOWNSTREAM, 0)))
    clock.now += 0.4
    assert handler.stalled(clock.now) is None
    handler.tts_text_sent()
    clock.now += 0.6
    assert handler.stalled(clock.now) is tts


def test_non_provider_errors_are_ignored(clinic: Deployment) -> None:
    handler, *_ = _handler(clinic)
    asyncio.run(handler.on_pipeline_error(None, ErrorFrame("x", processor=FrameProcessor())))
    assert not handler.escalated


# -- transfer ----------------------------------------------------------------------------------


@pytest.fixture
def no_drain(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(failures, "TRANSFER_DRAIN_S", 0.05)


class FakeTransfer:
    def __init__(self, *, error: Exception | None = None, delay: float = 0) -> None:
        self.lines: list[str] = []
        self.error, self.delay = error, delay

    async def __call__(self, line: str) -> None:
        self.lines.append(line)
        await asyncio.sleep(self.delay)
        if self.error:
            raise self.error


@pytest.mark.usefixtures("no_drain")
@pytest.mark.parametrize("broken", ["stt", "llm", "tts"])
def test_escalation_transfers_the_call(clinic: Deployment, broken: str) -> None:
    stage = Stage(broken, fails=1, permanent=True, llm=broken == "llm", tts=broken == "tts")
    transfer = FakeTransfer()
    played, escalated = _call(clinic, transfer=transfer, fallback_audio=b"clip", **{broken: stage})
    assert escalated
    assert transfer.lines == [TRANSFER_LINE]
    assert played == ""  # the phone provider speaks the line; we say nothing over it


def test_failed_transfer_apologizes_without_promising_a_person(clinic: Deployment) -> None:
    transfer = FakeTransfer(error=RuntimeError("twilio 500"))
    llm = Stage("llm", fails=1, permanent=True)
    assert _call(clinic, llm=llm, transfer=transfer) == (SORRY, True)
    assert transfer.lines == [TRANSFER_LINE]


def test_hung_transfer_times_out_and_apologizes(
    clinic: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(failures, "TRANSFER_TIMEOUT_S", 0.1)
    llm = Stage("llm", fails=1, permanent=True)
    assert _call(clinic, llm=llm, transfer=FakeTransfer(delay=60)) == (SORRY, True)


def test_failed_transfer_with_dead_tts_plays_the_clip(clinic: Deployment) -> None:
    clip = "pre-rendered apology " * 50
    tts = Stage("tts", fails=1, permanent=True, tts=True)
    transfer = FakeTransfer(error=RuntimeError("twilio 500"))
    result = _call(clinic, tts=tts, transfer=transfer, fallback_audio=clip.encode())
    assert result == (clip, True)


def test_stream_closing_does_not_cancel_a_transfer_in_flight(clinic: Deployment) -> None:
    handlers: list[ProviderFailureHandler] = []
    done: list[str] = []

    async def transfer(line: str) -> None:
        handlers[0].stop()  # what the transport's disconnect handler does
        await asyncio.sleep(0.05)
        done.append(line)
        raise RuntimeError("end the test call")

    # Escalate from the watchdog task, which stop() cancels.
    stt = Stage("stt")
    stt.last_message_at = 0.0
    _call(clinic, stt=stt, transfer=transfer, on_handler=handlers.append)
    assert done == [TRANSFER_LINE]


def _trigger_off(d: Deployment) -> Deployment:
    triggers = d.escalation.triggers.model_copy(update={"provider_failure": False})
    escalation = d.escalation.model_copy(update={"triggers": triggers})
    return d.model_copy(update={"escalation": escalation})


def test_no_transfer_when_provider_failure_trigger_off(clinic: Deployment) -> None:
    transfer = FakeTransfer()
    llm = Stage("llm", fails=1, permanent=True)
    assert _call(_trigger_off(clinic), llm=llm, transfer=transfer) == (SORRY, True)
    assert transfer.lines == []


def test_fallback_message_never_promises_a_transfer(clinic: Deployment) -> None:
    assert fallback_message(clinic) == f"{APOLOGY} {CALL_BACK}"
    assert handoff_line(clinic) == TRANSFER_LINE


def test_llm_attempt_gets_the_whole_budget_and_no_sdk_retries() -> None:
    # Measured: halving the budget per attempt turned slow-but-fine replies into escalations.
    d = load_deployment(CLINIC)
    for deployment in (without_fallback(d), on_anthropic(d)):  # Groq (default) and Claude
        _, llm, _ = build_services(
            deployment, {"DEEPGRAM_API_KEY": "x", "GROQ_API_KEY": "y", "ANTHROPIC_API_KEY": "z"}
        )
        assert llm._client.timeout == d.latency_budget.provider_timeout_ms / 1000
        assert llm._client.max_retries == 0


# -- a tool the model wasn't offered is its mistake, not an outage (D61) -----------------------

GROQ_WRONG_TOOL = (
    "Error during completion: Tool call validation failed: tool call validation failed: "
    "attempted to call tool 'choose_slot' which was not in request.tools"
)


class QueueWorker:
    def __init__(self) -> None:
        self.queued: list[Frame] = []

    async def queue_frame(self, frame: Frame) -> None:
        self.queued.append(frame)

    async def queue_frames(self, frames: list[Frame]) -> None:
        self.queued.extend(frames)


def test_a_wrong_tool_refusal_is_retried_with_a_correction_not_escalated(
    clinic: Deployment,
) -> None:
    # Found live: at the read-back the caller named another time, the model called
    # choose_slot (not offered there), Groq refused it twice and the call ended.
    handler, *_ = _handler(clinic)
    worker = QueueWorker()
    handler._worker = worker  # type: ignore[assignment]
    llm = handler._llm
    asyncio.run(handler.on_failure(llm, GROQ_WRONG_TOOL))
    assert not handler.escalated
    [frame] = worker.queued
    assert isinstance(frame, LLMMessagesAppendFrame) and frame.run_llm
    note = frame.messages[0]
    assert note["role"] == "developer" and "no choose_slot tool at this step" in note["content"]
    # Twice in one reply: the usual single retry (with the filler), then escalation.
    asyncio.run(handler.on_failure(llm, GROQ_WRONG_TOOL))
    assert not handler.escalated and isinstance(worker.queued[-1], LLMRunFrame)


def test_other_llm_errors_get_no_correction(clinic: Deployment) -> None:
    handler, *_ = _handler(clinic)
    worker = QueueWorker()
    handler._worker = worker  # type: ignore[assignment]
    asyncio.run(handler.on_failure(handler._llm, "Error during completion: 503"))
    assert not any(isinstance(f, LLMMessagesAppendFrame) for f in worker.queued)
