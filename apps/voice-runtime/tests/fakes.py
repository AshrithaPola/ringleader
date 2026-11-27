"""Stand-ins for STT, LLM and TTS, so whole calls run without any provider."""

import struct
from collections.abc import Mapping
from typing import Any

from pipecat.frames.frames import (
    Frame,
    InputAudioRawFrame,
    TranscriptionFrame,
    TTSAudioRawFrame,
    TTSSpeakFrame,
)
from pipecat.processors.frame_processor import (
    FrameDirection,
    FrameProcessor,
    FrameProcessorSetup,
)

from voice_runtime.config import Deployment

SPOKEN = struct.pack("<h", 8000) * 1600  # 200 ms of 8 kHz audio that is clearly not silence


class FakeSTT(FrameProcessor):
    """Records the caller audio it gets. fails: report a permanent failure on the first chunk."""

    last_message_at: float | None = None

    def __init__(self, *, fails: bool = False) -> None:
        super().__init__()
        self.fails = fails
        self.audio: list[InputAudioRawFrame] = []

    async def reconnect(self) -> bool:
        return True

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, InputAudioRawFrame):
            self.audio.append(frame)
            if self.fails:
                self.fails = False
                await self.set_usable(False)
                await self.push_error("stt is down")
        await self.push_frame(frame, direction)


class FakeTTS(FrameProcessor):
    def __init__(self) -> None:
        super().__init__()
        self.said: list[str] = []
        self.sample_rate = 0

    async def setup(self, setup: FrameProcessorSetup) -> None:
        await super().setup(setup)
        self.sample_rate = setup.audio_out_sample_rate

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, TTSSpeakFrame):
            self.said.append(frame.text)
            await self.push_frame(TTSAudioRawFrame(SPOKEN, 8000, 1))
        elif not isinstance(frame, TranscriptionFrame):
            await self.push_frame(frame, direction)


class Passthrough(FrameProcessor):
    """The LLM's seat. (A bare FrameProcessor forwards nothing.)"""

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        await self.push_frame(frame, direction)


class FakeProviders:
    """A ServicesFactory that remembers what it built."""

    def __init__(self, *, stt_fails: bool = False) -> None:
        self.stt_fails = stt_fails
        self.calls: list[tuple[FakeSTT, FakeTTS]] = []

    def __call__(
        self, _d: Deployment, _env: Mapping[str, Any]
    ) -> tuple[FakeSTT, FrameProcessor, FakeTTS]:
        stt, tts = FakeSTT(fails=self.stt_fails), FakeTTS()
        self.calls.append((stt, tts))
        return stt, Passthrough(), tts
