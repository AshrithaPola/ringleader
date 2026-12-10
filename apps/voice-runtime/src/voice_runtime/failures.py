"""No dead air when a provider fails or stalls.

- Slow LLM: no first token after 37.5% of the budget (1.5 s of 4 s): Ava says "One moment." while
  the same request carries on. Each attempt gets the whole budget (D16 has the measurements).
- LLM failure in the first half of the budget, while the service is still usable (5xx, overload,
  dropped connection): one retry, with the filler. A later failure (a timeout) leaves no budget.
- STT stall or transient error: Ava asks the caller to repeat and Flux reconnects, once.
  STT counts as recovered when a transcript arrives.
- Anything else, or the retry failing: escalate. On a phone call that transfers the live call to
  escalation.handoff_number with a spoken handoff line (see phone.py). Without a transfer (browser
  call, trigger off, or the transfer failing): apologize, ask to call back, end the call.
- STT stall: no message from Flux for the timeout while the caller is mid-turn (Flux updates every
  ~0.24 s while transcribing), or for 3x the timeout between turns (healthy idle gaps reach ~4 s).
- TTS stall: text handed to synthesis and no audio back within the timeout.
- TTS failure or stall: a transfer still works (the phone provider speaks the line). Otherwise
  TTS can't speak the apology, so a clip rendered at startup is played straight into the output
  transport (a stalled TTS can hold up frames queued behind it).
"""

import asyncio
import re
import time
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any, Protocol

import aiohttp
from loguru import logger
from pipecat.frames.frames import (
    EndFrame,
    ErrorFrame,
    InterruptionFrame,
    LLMFullResponseStartFrame,
    LLMMessagesAppendFrame,
    LLMRunFrame,
    LLMTextFrame,
    ProposedUserStartedSpeakingFrame,
    ProposedUserStoppedSpeakingFrame,
    TranscriptionFrame,
    TTSAudioRawFrame,
    TTSSpeakFrame,
    TTSStoppedFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
)
from pipecat.observers.base_observer import BaseObserver, FramePushed
from pipecat.pipeline.worker import PipelineWorker
from pipecat.processors.frame_processor import FrameProcessor

from voice_runtime.config import Deployment
from voice_runtime.llm_failover import FailureKind, LLMFailover, classify
from voice_runtime.observability import TRANSFERS

APOLOGY = "I'm sorry, I'm having trouble on my end."
CALL_BACK = "Please call back in a few minutes."
FILLER = "One moment."
REPEAT = "Sorry, I didn't catch that. Could you say that again?"
FALLBACK_SAMPLE_RATE = 24000  # the output transport resamples to whatever the line needs
_CHUNK = FALLBACK_SAMPLE_RATE * 2 // 50  # 20 ms of 16-bit mono
WATCH_INTERVAL_S = 0.25
STT_IDLE_FACTOR = 3  # measured: Flux goes quiet for up to ~4.1 s between turns on healthy calls
FILLER_AFTER = 0.375  # of the budget: Haiku's first token is ~0.6 s p50, ~1 s p95 here
TRANSFER_TIMEOUT_S = 5.0
TRANSFER_DRAIN_S = 5.0  # the provider closes our stream itself; this is the backstop
DUPLICATE_WINDOW_S = 0.5  # one LLM failure reported twice (timeout event + error frame)

# Hands the live call to a person, speaking the given line first. Raises if it couldn't.
Transfer = Callable[[str], Awaitable[None]]


class WatchedSTT(Protocol):
    last_message_at: float | None  # monotonic time of the last message from the provider

    async def reconnect(self) -> bool: ...


def handoff_line(d: Deployment) -> str:
    return f"{APOLOGY} {d.escalation.handoff_message}"


def fallback_message(d: Deployment) -> str:
    """Said when the call can't be handed over, so it must not promise a person."""
    return f"{APOLOGY} {CALL_BACK}"


async def render_fallback_audio(d: Deployment, api_key: str, timeout_s: float) -> bytes | None:
    """Pre-render the message with Deepgram's REST API so a TTS outage mid-call can still speak."""
    url = (
        "https://api.deepgram.com/v1/speak"
        f"?model={d.providers.tts.voice_id}&encoding=linear16"
        f"&sample_rate={FALLBACK_SAMPLE_RATE}&container=none"
    )
    try:
        async with (
            aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout_s)) as session,
            session.post(
                url,
                headers={"Authorization": f"Token {api_key}"},
                json={"text": fallback_message(d)},
            ) as resp,
        ):
            resp.raise_for_status()
            return await resp.read()
    except Exception as e:  # best effort: without it, only a TTS outage loses the apology
        logger.warning("fallback audio not rendered", error=repr(e))
        return None


# The provider refusing a tool the model named but wasn't offered at this step (Groq checks
# tool calls server-side and fails the request with a 400). That's the model's mistake, not an
# outage: retried as is it fails the same way, so the retry carries a correction (D61).
WRONG_TOOL = re.compile(r"attempted to call tool '([^']+)' which was not in request\.tools")


def correction(tool: str) -> Any:  # an OpenAI-style message; Pipecat types it as a union
    """For the model, never spoken: the tool it tried isn't one it has at this step."""
    return {"role": "developer", "content": (
        f"There is no {tool} tool at this step. Use only the tools you have now; if the caller "
        "wants something else, use the choice for it, or ask them.")}  # fmt: skip


class ProviderFailureHandler(BaseObserver):
    def __init__(
        self,
        worker: PipelineWorker,
        deployment: Deployment,
        *,
        stt: FrameProcessor,
        llm: FrameProcessor,
        tts: FrameProcessor,
        output: FrameProcessor,
        transfer: Transfer | None = None,
        clock: Callable[[], float] = time.monotonic,
        failover: LLMFailover | None = None,
    ) -> None:
        """failover: the deployment's fallback LLM and circuit breakers (D42); `llm` is then the
        switcher holding both, and failures come from either LLM inside it."""
        super().__init__()
        self._failover = failover
        self._llm_failed_over = False  # this reply
        self._last_llm_failure: tuple[int, float] | None = None
        self._worker, self._deployment = worker, deployment
        self._stt, self._llm, self._tts, self._output = stt, llm, tts, output
        self._clock = clock
        self._transfer = transfer
        self._handoff: asyncio.Task[None] | None = None
        self.timeout_s = deployment.latency_budget.provider_timeout_ms / 1000
        self.fallback_audio: bytes | None = None
        self.escalated = False
        self._llm_retried = False  # this turn
        self._llm_corrected = False  # a wrong-tool refusal was retried with a correction
        self._llm_started_at: float | None = None  # first attempt of the current reply
        self._filler_said = False
        self._stt_retried = False  # until STT produces a transcript again
        self._stt_window_start = 0.0  # a retry restarts the stall window
        self._tts_waiting_since: float | None = None
        self._caller_in_turn = False
        self._audio_stopped = False  # logged once while no caller audio reaches STT
        self._tasks: set[asyncio.Task[Any]] = set()

    # -- signals -----------------------------------------------------------------------------

    def _is_llm(self, processor: Any) -> bool:
        return processor is self._llm or bool(self._failover and self._failover.owns(processor))

    async def on_pipeline_error(self, _worker: Any, frame: ErrorFrame) -> None:
        failed = frame.processor
        if failed is not None and (failed in (self._stt, self._tts) or self._is_llm(failed)):
            kind = classify(frame.exception, frame.error)
            # OpenAI reports a timeout twice: the event (handled) and then this error frame.
            last = self._last_llm_failure
            duplicate = kind == "timeout" and last is not None and last[0] == id(failed)
            if duplicate and last is not None and self._clock() - last[1] < DUPLICATE_WINDOW_S:
                return
            await self.on_failure(failed, frame.error, kind)

    async def on_llm_timeout(self, llm: Any) -> None:
        failed = llm if self._is_llm(llm) else self._llm
        self._last_llm_failure = (id(failed), self._clock())
        await self.on_failure(failed, "completion timed out", "timeout")

    def tts_text_sent(self) -> None:
        if self._tts_waiting_since is None:
            self._tts_waiting_since = self._clock()

    async def on_push_frame(self, data: FramePushed) -> None:
        if not data.first_push:
            return
        frame = data.frame
        if isinstance(frame, LLMFullResponseStartFrame) and self._is_llm(data.source):
            if self._llm_started_at is None:  # a retry or a tool round keeps the first start
                self._llm_started_at = self._clock()
            if self._failover and self._failover.owns(data.source):
                self._failover.reply_started(data.source, self._clock())
        elif isinstance(frame, LLMTextFrame) and self._is_llm(data.source):
            # The LLM answered; a later failure gets its own retry and filler.
            self._llm_retried, self._llm_started_at, self._filler_said = False, None, False
            self._llm_corrected = False
            self._llm_failed_over = False
            if self._failover and self._failover.owns(data.source):
                self._failover.first_token(data.source, self._clock())
        elif isinstance(frame, TranscriptionFrame) and data.source is self._stt:
            self._stt_retried = False
        elif isinstance(frame, TTSAudioRawFrame | TTSStoppedFrame | InterruptionFrame):
            self._tts_waiting_since = None
        if isinstance(frame, InterruptionFrame):  # the caller moved on; so does this reply
            self._llm_retried, self._llm_started_at, self._filler_said = False, None, False
            self._llm_corrected = False
            self._llm_failed_over = False
        if isinstance(frame, UserStartedSpeakingFrame | ProposedUserStartedSpeakingFrame):
            if self._failover and not self._caller_in_turn:
                self._spawn(self._failover.choose_for_turn())  # long before this turn's reply
            self._caller_in_turn = True
        elif isinstance(frame, UserStoppedSpeakingFrame | ProposedUserStoppedSpeakingFrame):
            self._caller_in_turn = False

    # -- decisions ---------------------------------------------------------------------------

    async def on_failure(
        self, failed: FrameProcessor, error: str, kind: FailureKind = "other"
    ) -> None:
        if self.escalated:
            return
        wrong_tool = WRONG_TOOL.search(error) if self._is_llm(failed) else None
        if wrong_tool and not self._llm_corrected:
            self._llm_corrected = True  # once per reply, then the usual retry and escalation
            logger.warning("LLM called a tool it doesn't have here; retrying with a correction",
                           tool=wrong_tool.group(1))  # fmt: skip
            await self._worker.queue_frame(
                LLMMessagesAppendFrame([correction(wrong_tool.group(1))], run_llm=True)
            )
            return
        if self._is_llm(failed) and await self._fail_over(failed, kind):
            return
        # Pipecat marks a service unusable for failures a retry can't fix (bad key, unknown model).
        if self._is_llm(failed) and failed.is_usable and not self._llm_retried:
            started = self._llm_started_at
            if started is None or self._clock() - started < self.timeout_s / 2:
                self._llm_retried = True
                logger.warning("LLM failed; retrying once", error=error)
                await self._say_filler()
                await self._worker.queue_frame(LLMRunFrame())
                return
        if failed is self._stt and failed.is_usable and not self._stt_retried:
            self._stt_retried = True
            self._stt_window_start = self._clock()
            logger.warning("STT failed; asking caller to repeat and reconnecting", error=error)
            await self._worker.queue_frames([TTSSpeakFrame(REPEAT, append_to_context=False)])
            reconnect = getattr(self._stt, "reconnect", None)
            if callable(reconnect):
                self._spawn(reconnect())
            return
        await self.escalate(failed, error)

    async def _fail_over(self, failed: FrameProcessor, kind: FailureKind) -> bool:
        """A timeout, 5xx or 429: retry this reply on the other LLM, once per reply (D42, D53)."""
        if not self._failover or not self._failover.owns(failed):
            return False
        if self._llm_failed_over:
            self._failover.record(failed, kind)
            return False
        if not await self._failover.fail_over(failed, kind):
            return False
        self._llm_failed_over = True
        logger.warning("LLM failed; retrying on the other LLM", kind=kind)
        await self._say_filler()
        self._llm_started_at = self._clock()  # the other LLM gets its own budget
        await self._worker.queue_frame(LLMRunFrame())
        return True

    def stalled(self, now: float) -> FrameProcessor | None:
        last_stt = getattr(self._stt, "last_message_at", None)
        if last_stt is not None:
            last_stt = max(last_stt, self._stt_window_start)
        stt_limit = self.timeout_s * (1 if self._caller_in_turn else STT_IDLE_FACTOR)
        if last_stt is not None and now - last_stt > stt_limit:
            sent_ago = getattr(self._stt, "audio_sent_s_ago", None)
            if isinstance(sent_ago, int | float) and sent_ago > stt_limit:
                # No caller audio reached STT either, so its quiet is the line's: a phone line
                # streams silence even when the caller says nothing, so this is a caller who
                # hung up (or an eval's caller that finished), not a provider failure (D77).
                if not self._audio_stopped:
                    self._audio_stopped = True
                    logger.info("caller audio stopped; a silence, not a provider stall",
                                audio_sent_s_ago=sent_ago)  # fmt: skip
                return None
            self._audio_stopped = False
            return self._stt
        if self._tts_waiting_since is not None and now - self._tts_waiting_since > self.timeout_s:
            return self._tts
        return None

    def start(self) -> None:
        self._spawn(self.watch())

    def _spawn(self, coro: Coroutine[Any, Any, Any]) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def stop(self) -> None:
        for task in self._tasks:
            task.cancel()

    async def _say_filler(self) -> None:
        if self._filler_said:
            return
        self._filler_said = True
        # Straight to TTS: the LLM holds its input queue while it generates.
        await self._tts.queue_frame(TTSSpeakFrame(FILLER, append_to_context=False))

    async def watch(self) -> None:
        """Run for the whole call: filler for a slow LLM, escalation for a stalled STT/TTS."""
        while not self.escalated:
            await asyncio.sleep(min(WATCH_INTERVAL_S, self.timeout_s / 10))
            now = self._clock()
            started = self._llm_started_at
            if started is not None and now - started > self.timeout_s * FILLER_AFTER:
                await self._say_filler()
            if (stalled := self.stalled(now)) is not None:
                last = getattr(stalled, "last_message_at", None) or self._tts_waiting_since or now
                logger.warning(
                    "provider stalled",
                    source=stalled.name.split("#")[0],
                    silent_s=round(now - max(last, self._stt_window_start), 2),
                    caller_in_turn=self._caller_in_turn,
                    audio_sent_s_ago=getattr(stalled, "audio_sent_s_ago", None),
                )
                await self.on_failure(stalled, "stopped responding")

    async def escalate(self, failed: FrameProcessor, error: str) -> None:
        if self.escalated:
            return
        self.escalated = True
        logger.error("provider failure; escalating", source=failed.name.split("#")[0], error=error)
        # Its own task, outside stop(): the caller's stream closing mid-transfer (which is what
        # a successful transfer does) must not cancel the request.
        self._handoff = asyncio.create_task(self._hand_off(failed))

    async def _hand_off(self, failed: FrameProcessor) -> None:
        # triggers.provider_failure=false means "don't transfer", not "say nothing".
        wanted = self._deployment.escalation.triggers.provider_failure is not False
        if self._transfer and wanted:
            try:
                line = handoff_line(self._deployment)
                await asyncio.wait_for(self._transfer(line), TRANSFER_TIMEOUT_S)
            except Exception as e:
                logger.error("transfer failed", error=repr(e))
            else:
                logger.info("call transferred")
                TRANSFERS.labels(self._deployment.customer.id, "cold", "started").inc()
                await asyncio.sleep(TRANSFER_DRAIN_S)
                await self._worker.cancel()
                return
        if failed is self._tts:
            await self._play_clip_and_hang_up()
        else:
            # EndFrame drains the queue first, so the message plays out before the call ends.
            await self._worker.queue_frames(
                [TTSSpeakFrame(fallback_message(self._deployment)), EndFrame()]
            )

    async def _play_clip_and_hang_up(self) -> None:
        audio = self.fallback_audio or b""
        if not audio:
            logger.error("TTS failed and no fallback audio; caller hears silence")
        for i in range(0, len(audio), _CHUNK):
            chunk = TTSAudioRawFrame(audio[i : i + _CHUNK], FALLBACK_SAMPLE_RATE, 1)
            await self._output.queue_frame(chunk)
        await asyncio.sleep(len(audio) / 2 / FALLBACK_SAMPLE_RATE + 0.5)  # let it play out
        await self._worker.cancel()  # not EndFrame: it would queue behind the stuck TTS
