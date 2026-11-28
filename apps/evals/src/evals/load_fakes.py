"""Stand-ins for Flux, Claude and Aura in the load-test server (D44), with realistic delays.

They emit the frames the real services emit, so everything around them (turn taking, the
conversation graph, tools on the real gateway, the guardrail, the transport) runs as on a call.
"""

import asyncio
import random
import resource
import time
import uuid
from collections.abc import Mapping
from typing import Any

import numpy as np
from pipecat.frames.frames import (
    Frame,
    FunctionCallFromLLM,
    InputAudioRawFrame,
    InterimTranscriptionFrame,
    LLMContextFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
    ProposedUserStartedSpeakingFrame,
    ProposedUserStoppedSpeakingFrame,
    TranscriptionFrame,
    TTSAudioRawFrame,
    TTSSpeakFrame,
    TTSTextFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor, FrameProcessorSetup
from pipecat.services.llm_service import LLMService

from evals.load import CHARS_PER_SECOND, Delays
from voice_runtime.config import Deployment
from voice_runtime.session import FallbackClip

SPEECH_RMS = 1000  # 8 kHz PCM after the serializer: the callers' tone is far above this


class LoadSTT(FrameProcessor):
    """Flux's frames from audio energy: speech starts a turn, `endpoint_ms` of silence ends it
    with the next scripted line as the final transcript."""

    last_message_at: float | None = None

    def __init__(self, lines: list[str], endpoint_ms: float) -> None:
        super().__init__()
        self.lines = list(lines)
        self.endpoint_s = endpoint_ms / 1000
        self.speaking = False
        self.silent_s = 0.0

    async def reconnect(self) -> bool:
        return True

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if not isinstance(frame, InputAudioRawFrame):
            await self.push_frame(frame, direction)
            return
        self.last_message_at = time.monotonic()
        pcm = np.frombuffer(frame.audio, dtype="<i2").astype(np.float64)
        loud = pcm.size > 0 and float(np.sqrt(np.mean(pcm**2))) > SPEECH_RMS
        if loud:
            self.silent_s = 0.0
            if not self.speaking and self.lines:
                self.speaking = True
                await self.broadcast_frame(ProposedUserStartedSpeakingFrame)
                await self.push_frame(InterimTranscriptionFrame(self.lines[0], "caller", "t"))
        elif self.speaking:
            self.silent_s += pcm.size / frame.sample_rate
            if self.silent_s >= self.endpoint_s:
                self.speaking = False
                text = self.lines.pop(0)
                await self.push_frame(TranscriptionFrame(text, "caller", "t", finalized=True))
                await self.broadcast_frame(ProposedUserStoppedSpeakingFrame)


class LoadLLM(LLMService):
    """Claude's part of the load conversation, decided from the tools the node offers:
    start verification, ask for details, verify (the seeded patient), look up appointments,
    answer, say goodbye. Each request waits a first-token delay; text streams in pieces."""

    def __init__(self, delays: Delays, patient: tuple[str, str], seed: int) -> None:
        super().__init__()
        self.delays, self.patient = delays, patient
        self.rng = random.Random(seed)
        self.asked = self.looked = self.answered = False

    def _decide(self, tools: set[str]) -> dict[str, Any]:
        if "start_verification" in tools:
            return {"call": "start_verification"}
        if "verify_caller" in tools:
            if not self.asked:
                self.asked = True
                return {
                    "say": "Sure. Could you spell your full name and give me your date of birth?"
                }
            name, dob = self.patient
            return {"call": "verify_caller", "args": {"full_name": name, "date_of_birth": dob}}
        if "find_patient_appointments" in tools and not self.looked:
            self.looked = True
            return {"call": "find_patient_appointments"}
        if not self.answered:
            self.answered = True
            return {"say": "Thanks. I can see your upcoming appointment with us. Anything else?"}
        return {"say": "Glad I could help. Goodbye!"}

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if not isinstance(frame, LLMContextFrame):
            await self.push_frame(frame, direction)
            return
        tools = {t.name for t in getattr(frame.context.tools, "standard_tools", []) or []}
        d = self.delays
        await asyncio.sleep(max(0.0, d.llm_ttft_ms + self.rng.uniform(-1, 1) * d.llm_jitter_ms)
                            / 1000)  # fmt: skip
        action = self._decide(tools)
        await self.push_frame(LLMFullResponseStartFrame())
        if "say" in action:
            words = str(action["say"]).split(" ")
            for i in range(0, len(words), 4):
                await self.push_frame(LLMTextFrame(" ".join(words[i : i + 4]) + " "))
                await asyncio.sleep(0.02)
        else:
            await self.run_function_calls([FunctionCallFromLLM(
                function_name=str(action["call"]), tool_call_id=f"toolu_{uuid.uuid4().hex[:8]}",
                arguments=action.get("args") or {}, context=frame.context,
            )])  # fmt: skip
        await self.push_frame(LLMFullResponseEndFrame())


class LoadTTS(FrameProcessor):
    """Aura's part: a first-audio delay per reply, then audio as long as the text takes to say."""

    def __init__(self, ttfb_ms: float, cps: float = CHARS_PER_SECOND) -> None:
        super().__init__()
        self.ttfb_s, self.cps = ttfb_ms / 1000, cps
        self.rate = 8000
        self._waited = False

    async def setup(self, setup: FrameProcessorSetup) -> None:  # type: ignore[override]
        await super().setup(setup)
        self.rate = setup.audio_out_sample_rate or 8000

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, LLMFullResponseStartFrame):
            self._waited = False
            await self.push_frame(frame, direction)
        elif isinstance(frame, LLMTextFrame | TTSSpeakFrame) and frame.text.strip():
            if isinstance(frame, TTSSpeakFrame) or not self._waited:
                await asyncio.sleep(self.ttfb_s)
                self._waited = True
            await self.push_frame(TTSTextFrame(frame.text, "sentence"))
            seconds = max(0.2, len(frame.text) / self.cps)
            tone = (4000 * np.sin(2 * np.pi * 440 * np.arange(int(seconds * self.rate))
                                  / self.rate)).astype("<i2").tobytes()  # fmt: skip
            step = int(0.1 * self.rate) * 2  # 100 ms chunks, as a streaming TTS sends them
            for i in range(0, len(tone), step):
                await self.push_frame(TTSAudioRawFrame(tone[i : i + step], self.rate, 1))
        elif not isinstance(frame, TranscriptionFrame):
            await self.push_frame(frame, direction)


class LoadServices:
    """A ServicesFactory: fresh fakes per call."""

    def __init__(self, delays: Delays, patient: tuple[str, str]) -> None:
        self.delays, self.patient = delays, patient
        self.n = 0

    def __call__(self, _d: Deployment, _env: Mapping[str, str]) -> tuple[Any, Any, Any]:
        from evals.load import caller_lines

        self.n += 1
        return (LoadSTT(caller_lines(self.patient), self.delays.endpoint_ms),
                LoadLLM(self.delays, self.patient, seed=self.n), LoadTTS(self.delays.tts_ttfb_ms, self.delays.speech_cps))  # fmt: skip


class NoClip(FallbackClip):
    """No apology clip: the real one renders it with Deepgram."""

    def __init__(self, d: Deployment) -> None:
        super().__init__(d, {})

    def get(self) -> bytes | None:
        return None


class LoopLag:
    """Event-loop lag (how late a 10 ms sleep wakes up) and CPU use since the last reset."""

    def __init__(self) -> None:
        self.samples: list[float] = []
        self._reset_at = time.monotonic()
        self._cpu_at = self._cpu()
        self._task: asyncio.Task[None] | None = None

    @staticmethod
    def _cpu() -> float:
        u = resource.getrusage(resource.RUSAGE_SELF)
        return u.ru_utime + u.ru_stime

    async def run(self) -> None:
        while True:
            t = time.monotonic()
            await asyncio.sleep(0.01)
            self.samples.append(max(0.0, time.monotonic() - t - 0.01) * 1000)

    def read(self, *, reset: bool) -> dict[str, float]:
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(self.run())
        lag = sorted(self.samples) or [0.0]
        wall = max(1e-6, time.monotonic() - self._reset_at)
        out = {"lag_p99_ms": lag[min(len(lag) - 1, int(0.99 * len(lag)))],
               "lag_max_ms": lag[-1], "cpu_pct": (self._cpu() - self._cpu_at) / wall * 100}  # fmt: skip
        if reset:
            self.samples, self._reset_at, self._cpu_at = [], time.monotonic(), self._cpu()
        return out


def loop_lag_sampler() -> LoopLag:
    return LoopLag()
