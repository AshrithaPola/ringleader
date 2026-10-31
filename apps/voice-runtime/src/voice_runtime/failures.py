"""No dead air: when a provider fails, apologize, give the escalation message, end the call.

STT or LLM failure: the message is spoken through TTS as usual.
TTS failure: TTS can't speak it, so a clip rendered when the call started is played instead.
"""

from typing import Any

import aiohttp
from loguru import logger
from pipecat.frames.frames import EndFrame, ErrorFrame, Frame, TTSAudioRawFrame, TTSSpeakFrame
from pipecat.pipeline.worker import PipelineWorker
from pipecat.processors.frame_processor import FrameProcessor

from voice_runtime.config import Deployment

APOLOGY = "I'm sorry, I'm having trouble on my end."
CALL_BACK = "Please call back in a few minutes."
FALLBACK_SAMPLE_RATE = 24000  # the output transport resamples to whatever the line needs
_CHUNK = FALLBACK_SAMPLE_RATE * 2 // 50  # 20 ms of 16-bit mono


def fallback_message(d: Deployment) -> str:
    # triggers.provider_failure=false means "don't promise a transfer", not "say nothing".
    if d.escalation.triggers.provider_failure is False:
        return f"{APOLOGY} {CALL_BACK}"
    return f"{APOLOGY} {d.escalation.handoff_message}"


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


class ProviderFailureHandler:
    """Reacts to the first STT/LLM/TTS failure in a call; later ones are already handled."""

    def __init__(
        self,
        worker: PipelineWorker,
        deployment: Deployment,
        stt: FrameProcessor,
        llm: FrameProcessor,
        tts: FrameProcessor,
    ) -> None:
        self._worker, self._deployment = worker, deployment
        self._stt, self._llm, self._tts = stt, llm, tts
        self.fallback_audio: bytes | None = None
        self.triggered = False

    async def on_pipeline_error(self, _worker: Any, frame: ErrorFrame) -> None:
        if frame.processor in (self._stt, self._llm, self._tts):
            await self.handle(frame.processor, frame.error)

    async def on_llm_timeout(self, _llm: Any) -> None:
        await self.handle(self._llm, "completion timed out")

    async def handle(self, failed: FrameProcessor | None, error: str) -> None:
        if self.triggered:
            return
        self.triggered = True
        source = failed.name.split("#")[0] if failed else "unknown"
        logger.error("provider failure; escalating", source=source, error=error)
        frames: list[Frame]
        if failed is self._tts:
            audio = self.fallback_audio or b""
            if not audio:
                logger.error("TTS failed and no fallback audio; caller hears silence")
            frames = [
                TTSAudioRawFrame(audio[i : i + _CHUNK], FALLBACK_SAMPLE_RATE, 1)
                for i in range(0, len(audio), _CHUNK)
            ]
        else:
            frames = [TTSSpeakFrame(fallback_message(self._deployment))]
        # EndFrame drains the queue first, so the message plays out before the call ends.
        # shortcut: phone calls hang up here too; step 7 transfers to escalation.handoff_number.
        await self._worker.queue_frames([*frames, EndFrame()])
