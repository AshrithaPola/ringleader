"""Stand-ins for STT, LLM and TTS, so whole calls run without any provider."""

import json
import struct
from collections.abc import Mapping
from typing import Any

import httpx2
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


def on_anthropic(d: Deployment) -> Deployment:
    """The deployment on Claude, with no fallback: the tests that mock Anthropic's API keep
    covering it now that Groq is the default (D53)."""
    llm = d.providers.llm.model_copy(
        update={"provider": "anthropic", "model": "claude-haiku-5-5", "effort": None,
                "max_output_tokens": 200}
    )  # fmt: skip
    providers = d.providers.model_copy(update={"llm": llm, "llm_fallback": None})
    return d.model_copy(update={"providers": providers})


# -- Groq's API, mocked at the HTTP layer (D53) ------------------------------------------------
# Groq speaks OpenAI's chat completions, streamed as server-sent events. gpt-oss streams its
# reasoning in a separate `reasoning` field before the content; it must never reach TTS.


def _chunk(delta: dict[str, Any], finish: str | None = None) -> dict[str, Any]:
    return {
        "id": "chatcmpl-test", "object": "chat.completion.chunk", "created": 0,
        "model": "openai/gpt-oss-120b",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }  # fmt: skip


def groq_text(text: str, reasoning: str = "The caller wants help.") -> list[dict[str, Any]]:
    return [
        _chunk({"role": "assistant", "reasoning": reasoning}),
        _chunk({"content": text}),
        _chunk({}, "stop"),
    ]


def groq_tool_call(name: str, args: dict[str, Any], call_id: str = "call_wired") -> list[Any]:
    call = {"index": 0, "id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}  # fmt: skip
    return [
        _chunk({"role": "assistant", "reasoning": "I should check who this is."}),
        _chunk({"tool_calls": [call]}),
        _chunk({}, "tool_calls"),
    ]


def groq_transport(
    replies: list[list[dict[str, Any]] | int], sent: list[dict[str, Any]]
) -> httpx2.MockTransport:
    """Answers each chat completion with the next reply: a list of chunks, or an HTTP status
    (e.g. 429, with Groq's retry-after header). Records every request body in `sent`."""

    def handle(request: httpx2.Request) -> httpx2.Response:
        assert request.url.host == "api.groq.com", request.url
        sent.append(json.loads(request.content))
        reply = replies.pop(0) if replies else groq_text("...")
        if isinstance(reply, int):
            body = {"error": {"message": "Rate limit reached", "type": "tokens",
                              "code": "rate_limit_exceeded"}}  # fmt: skip
            return httpx2.Response(reply, json=body, headers={"retry-after": "2"})
        usage = {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110}
        events = [*reply, {**_chunk({}), "choices": [], "usage": usage}]
        body = "".join(f"data: {json.dumps(e)}\n\n" for e in events) + "data: [DONE]\n\n"
        return httpx2.Response(
            200, content=body.encode(), headers={"content-type": "text/event-stream"}
        )

    return httpx2.MockTransport(handle)
