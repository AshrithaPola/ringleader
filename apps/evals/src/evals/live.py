"""Live eval runs (D33): a scenario as a real call to the real models, with a synthesized caller.

What is real: the pipeline (build_worker), the deployment's conversation graph, and, through
`services` (default: voice_runtime.pipeline.build_services), the real Flux STT, the deployment's
LLM (Groq by default, D53) and Aura TTS. The caller's lines are synthesized speech (`CallerVoice`, default Deepgram Aura with a
different voice from the agent's), streamed into the pipeline at real-time pace from a
"microphone" that sends silence between lines, as a phone would. The agent's audio is "played"
on a real-time clock (`PlaybackOutput`), so Ava is speaking for as long as her audio lasts:
barge-in, the production latency observer and end-of-turn behave as on a call.

What stays simulated: the tool gateway (SimGateway, as in fake mode), transfers and the phone
network. The scenario's `agent:` script is ignored: the model decides.

Both provider seams (`services`, `CallerVoice`) are injectable, so tests run this whole path with
fakes and mocked LLM APIs; nothing here calls a provider unless given real ones.

On Groq's free plan the LLM's HTTP client is throttled (evals.ratelimit): `llm_http` carries the
limiter, and `held` tells the conversation when the limiter is holding a request, so waiting
for the agent's reply doesn't time out while the rate limit, not the model, is the delay.
"""

import asyncio
import json
import time
from collections.abc import Awaitable, Callable, Mapping
from functools import partial
from typing import Any, Protocol

import httpx
import httpx2
from loguru import logger
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    Frame,
    FunctionCallCancelFrame,
    FunctionCallInProgressFrame,
    FunctionCallResultFrame,
    InputAudioRawFrame,
    InterruptionFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    MetricsFrame,
    OutputAudioRawFrame,
    TTSAudioRawFrame,
    TTSStartedFrame,
    TTSStoppedFrame,
    TTSTextFrame,
)
from pipecat.metrics.metrics import (
    LLMUsageMetricsData,
    STTUsageMetricsData,
    TTSUsageMetricsData,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.transports.base_transport import BaseTransport
from pipecat.workers.runner import WorkerRunner

from evals.audio import CALLER_VOICE, CONDITIONS, CallerLine, Condition
from evals.scenario import Scenario
from evals.sim import Passthrough, Record, SimGateway, flow_and_client, record_logs
from voice_runtime.config import Deployment
from voice_runtime.pipeline import (
    LLM_KEYS,
    ServicesFactory,
    build_services,
    build_worker,
    without_fallback,
)
from voice_runtime.tracing import current_ids, tracer
from voice_runtime.transcripts import Transcript

LIVE_KEYS = ("DEEPGRAM_API_KEY",)  # plus the primary LLM's key (LLM_KEYS), per deployment
CALLER_VOICE_MODEL = CALLER_VOICE  # not the agent's voice, so transcripts are unambiguous
MIC_RATE = 16000
CHUNK_S = 0.02
CHUNK_BYTES = int(MIC_RATE * CHUNK_S) * 2  # 16-bit mono
SILENCE = b"\x00" * CHUNK_BYTES
# The agent's turn is over once nothing is in flight (an LLM response, a tool call, TTS, audio
# still playing) and it has then been silent this long: a pause, not a guess at how long a tool
# call takes (that was a fixed 2 s, and the caller talked over slow tool round trips).
QUIET_S = 0.8
# After a tool result the LLM runs again; the next response must start within this, or the
# turn is taken to be over (end_call, a transfer, a result with run_llm off).
NEXT_RESPONSE_S = 1.5
REPLY_TIMEOUT_S = 15.0  # longest wait for the agent to start or finish a reply
AGENT_TEXT_GAP_S = 1.0  # spoken words closer than this belong to the same utterance


class CallerVoice(Protocol):
    """Turns a caller line into speech: 16 kHz, 16-bit mono PCM."""

    async def synthesize(self, text: str) -> bytes: ...


class DeepgramCallerVoice:
    """The real caller voice: Deepgram's speak REST API (the same call as scripts/test_call.py)."""

    URL = "https://api.deepgram.com/v1/speak"

    def __init__(
        self, api_key: str, model: str = CALLER_VOICE_MODEL, http: httpx.AsyncClient | None = None
    ) -> None:
        self.api_key, self.model = api_key, model
        self.http = http or httpx.AsyncClient(timeout=30)

    async def synthesize(self, text: str) -> bytes:
        params = {"model": self.model, "encoding": "linear16", "sample_rate": str(MIC_RATE),
                  "container": "none"}  # fmt: skip
        resp = await self.http.post(
            self.URL, params=params, json={"text": text},
            headers={"Authorization": f"Token {self.api_key}"},
        )  # fmt: skip
        resp.raise_for_status()
        return resp.content

    async def aclose(self) -> None:
        await self.http.aclose()


def missing_keys(env: Mapping[str, str], scenarios: list[Scenario] | None = None) -> list[str]:
    """Deepgram's key and each scenario deployment's primary LLM key (Groq by default)."""
    llm = [LLM_KEYS.get(s.deployment.providers.llm.provider, "") for s in scenarios or []]
    keys = dict.fromkeys([*LIVE_KEYS, *(k for k in llm if k)])
    return [k for k in keys if not env.get(k)]


def live_services(s: Scenario, llm_http: httpx2.AsyncClient | None = None) -> ServicesFactory:
    """The production services, with the system prompt's "now" set to the scenario's clock.
    `llm_http`: the LLM's HTTP client (a rate-limited one on Groq's free plan, D53)."""
    # The primary model only: the fallback LLM is mock-tested (D42), not what the evals measure.
    return lambda d, env: build_services(without_fallback(d), env, now=s.clock, llm_http=llm_http)


class AgentTurn:
    """Is the agent still taking its turn? Read from the frames that reach the output: an open
    LLM response, tool calls in flight, the LLM about to run again after a result, open TTS."""

    def __init__(self) -> None:
        self.responding = False
        self.synthesizing = False
        self.calls: set[str] = set()
        self.next_response_by = 0.0  # after a tool result: the LLM should start again by then
        self.last_activity = 0.0

    def see(self, frame: Frame, now: float) -> None:
        if isinstance(frame, LLMFullResponseStartFrame):
            self.responding, self.next_response_by = True, 0.0
        elif isinstance(frame, LLMFullResponseEndFrame):
            self.responding = False
        elif isinstance(frame, TTSStartedFrame):
            self.synthesizing = True
        elif isinstance(frame, TTSStoppedFrame):
            self.synthesizing = False
        elif isinstance(frame, FunctionCallInProgressFrame):
            self.calls.add(frame.tool_call_id)
        elif isinstance(frame, FunctionCallResultFrame):
            self.calls.discard(frame.tool_call_id)
            props = frame.properties
            if frame.run_llm is not False and (props is None or props.run_llm is not False):
                self.next_response_by = now + NEXT_RESPONSE_S
        elif isinstance(frame, FunctionCallCancelFrame):
            self.calls.discard(frame.tool_call_id)
        elif isinstance(frame, InterruptionFrame):  # the response and its speech are dropped
            self.responding = self.synthesizing = False
            self.next_response_by = 0.0
        else:
            return
        self.last_activity = now

    def in_progress(self, now: float) -> bool:
        return (self.responding or self.synthesizing or bool(self.calls)
                or now < self.next_response_by)  # fmt: skip

    def over(self, now: float, playing_until: float, quiet_s: float) -> bool:
        """Nothing in flight, the audio played out, then `quiet_s` of silence."""
        if self.in_progress(now) or now < playing_until:
            return False
        return now - max(self.last_activity, playing_until) >= quiet_s


class PlaybackOutput(FrameProcessor):
    """The agent's side of the line: plays audio on a real-time clock and records what it hears.

    Emits BotStarted/StoppedSpeaking like a real output transport, stops "playing" on an
    interruption, and collects spoken text, first-audio times and usage metrics for the Record.
    """

    def __init__(self, record: Record, usage: dict[str, float]) -> None:
        super().__init__()
        self.record, self.usage = record, usage
        self.playing_until = 0.0
        self.speaking = False
        self.audio_times: list[float] = []  # when each agent utterance started playing
        self.turn = AgentTurn()
        self._last_text_at = 0.0
        self._ticker: asyncio.Task[None] | None = None

    @property
    def busy(self) -> bool:
        return time.monotonic() < self.playing_until

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        now = time.monotonic()
        self.turn.see(frame, now)
        if isinstance(frame, TTSAudioRawFrame | OutputAudioRawFrame):
            seconds = len(frame.audio) / 2 / frame.sample_rate / max(frame.num_channels, 1)
            if not self.speaking:
                self.speaking = True
                self.audio_times.append(now)
                await self.broadcast_frame(BotStartedSpeakingFrame)
                self._ticker = self._ticker or asyncio.create_task(self._watch_playback())
            self.playing_until = max(now, self.playing_until) + seconds
        elif isinstance(frame, TTSTextFrame) and frame.text.strip():
            said = self.record.agent_said
            if (
                said
                and not said[-1][1].startswith("<call ")
                and now - self._last_text_at < AGENT_TEXT_GAP_S
            ):
                said[-1] = (said[-1][0], f"{said[-1][1]} {frame.text.strip()}")
            else:
                said.append((now, frame.text.strip()))
            self._last_text_at = now
        elif isinstance(frame, InterruptionFrame):
            self.playing_until = now
        elif isinstance(frame, MetricsFrame):
            self._count(frame)
        await self.push_frame(frame, direction)

    async def _watch_playback(self) -> None:
        try:
            while True:
                await asyncio.sleep(CHUNK_S)
                if self.speaking and not self.busy:
                    self.speaking = False
                    await self.broadcast_frame(BotStoppedSpeakingFrame)
        except asyncio.CancelledError:
            pass

    def _count(self, frame: MetricsFrame) -> None:
        for data in frame.data:
            if isinstance(data, LLMUsageMetricsData):
                u = data.value
                self.usage["llm_input_tokens"] += (u.prompt_tokens or 0) + (
                    u.cache_read_input_tokens or 0) + (u.cache_creation_input_tokens or 0)  # fmt: skip
                self.usage["llm_output_tokens"] += u.completion_tokens or 0
            elif isinstance(data, TTSUsageMetricsData):
                self.usage["agent_tts_chars"] += data.value
            elif isinstance(data, STTUsageMetricsData):
                self.usage["stt_seconds"] += data.value.audio_seconds

    async def cleanup(self) -> None:
        if self._ticker:
            self._ticker.cancel()
        await super().cleanup()  # type: ignore[no-untyped-call]


class LiveTransport(BaseTransport):
    def __init__(self, output: PlaybackOutput) -> None:
        super().__init__()
        self._in, self._out = Passthrough(), output
        self._register_event_handler("on_client_connected")
        self._register_event_handler("on_client_disconnected")

    def input(self) -> FrameProcessor:
        return self._in

    def output(self) -> FrameProcessor:
        return self._out


class Microphone:
    """The caller's microphone: silence, or a queued line, in 20 ms chunks at real-time pace,
    through the run's audio condition (noise, the phone channel; evals.audio, D43)."""

    def __init__(self, worker: Any, line: CallerLine | None = None) -> None:
        self.worker = worker
        self.line = line or CallerLine(CONDITIONS["clean"])
        self._pending = bytearray()
        self.finished = asyncio.Event()  # set when the queued speech has all been sent
        self.finished.set()

    def say(self, audio: bytes) -> None:
        self._pending.extend(audio)
        self.finished.clear()

    async def run(self) -> None:
        start = time.monotonic()
        sent = 0
        while True:
            chunk = bytes(self._pending[:CHUNK_BYTES])
            del self._pending[:CHUNK_BYTES]
            if not self._pending:
                self.finished.set()
            chunk = chunk.ljust(CHUNK_BYTES, b"\x00") if chunk else SILENCE
            heard = self.line.chunk(chunk)
            await self.worker.queue_frame(InputAudioRawFrame(heard, self.line.condition.rate, 1))
            sent += 1
            await asyncio.sleep(max(0.0, start + sent * CHUNK_S - time.monotonic()))


async def run_live(
    scenario: Scenario,
    *,
    env: Mapping[str, str],
    voice: CallerVoice,
    services: ServicesFactory | None = None,
    timeout_s: float = 240,
    quiet_s: float = QUIET_S,
    reply_timeout_s: float = REPLY_TIMEOUT_S,
    condition: Condition = CONDITIONS["clean"],
    held: Callable[[], bool] = lambda: False,
    save: Callable[[Transcript], Awaitable[None]] | None = None,
) -> Record:
    """`condition`: how the caller's audio reaches the pipeline (evals.audio). The caller's
    voice model is the caller of this function's business (`voice`); the condition names it.
    `held`: true while a rate limiter holds the LLM's request; reply waits are extended then.
    `save`: stores the finished call like the server does (--save-calls), for the post-call
    plane; inside the call span, so its trace id is stored with it."""
    record = Record(mode="live", condition=condition.name)
    usage: dict[str, float] = dict.fromkeys(
        ("llm_input_tokens", "llm_output_tokens", "stt_seconds", "agent_tts_chars",
         "caller_tts_chars"), 0.0)  # fmt: skip
    gateway = SimGateway(scenario)
    gateway.record = record
    # One trace per call, as in production (session.py): the flow is built inside the call
    # span so its node spans are children of it. Exported only with OTEL_EXPORTER_OTLP_ENDPOINT.
    call_span = tracer().start_as_current_span("call", attributes={
        "customer.id": scenario.deployment.customer.id, "call.channel": "eval",
        "eval.scenario": scenario.name, "eval.condition": condition.name,
    })  # fmt: skip
    with call_span as span, record_logs(record):
        flow, client, call_id = flow_and_client(scenario, gateway, record)
        span.set_attribute("call.id", call_id)
        output = PlaybackOutput(record, usage)
        transport = LiveTransport(output)
        transcript = Transcript(call_id, scenario.deployment.customer.id, "webrtc")
        transcript.trace_id = current_ids().get("trace_id")
        worker = build_worker(
            transport, scenario.deployment, env, transcript,
            services=services or live_services(scenario), flow=flow, call_id=call_id,
            usage_metrics=True, sample_rate=condition.rate if condition.phone else None,
        )  # fmt: skip
        try:
            await asyncio.wait_for(
                _converse(scenario, worker, transport, output, voice, record, usage,
                          quiet_s, reply_timeout_s, CallerLine(condition), held),
                timeout_s,
            )  # fmt: skip
        except TimeoutError:
            record.error = "timed out"
        except Exception as e:  # a provider error ends this scenario, not the whole run
            record.error = f"{type(e).__name__}"
            logger.error("live scenario failed", scenario=scenario.name, error=type(e).__name__)
        finally:
            flow.close()
            await client.aclose()
        record.call_id = call_id
        if save is not None and transcript.turns:
            await save(transcript)
    record.transcript = [(t.role, t.text, t.interrupted) for t in transcript.turns]
    record.turn_metadata = [t.metadata for t in transcript.turns]
    record.compliance = transcript.compliance.as_json() if transcript.compliance else {}
    record.ttfa_ms = _ttfa_from_logs(record.logs)
    record.usage = usage
    return record


def turn_over(
    output: PlaybackOutput, last_heard: float, quiet_s: float, held: Callable[[], bool],
    now: float,
) -> bool:  # fmt: skip
    """May the caller speak? Not while the rate limiter holds the agent's request (it isn't
    done, just waiting), and not until its turn is over (AgentTurn) and `quiet_s` has passed
    since the caller last finished, so a reply that hasn't started yet gets its chance."""
    if held():
        return False
    return output.turn.over(now, output.playing_until, quiet_s) and now - last_heard >= quiet_s


async def _wait(
    cond: Callable[[], bool], timeout_s: float, held: Callable[[], bool] = lambda: False
) -> bool:
    """Until `cond`, for `timeout_s`, not counting time while `held` (a throttled request)."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if cond():
            return True
        if held():
            deadline += CHUNK_S
        await asyncio.sleep(CHUNK_S)
    return False


async def _converse(
    s: Scenario, worker: Any, transport: LiveTransport, output: PlaybackOutput,
    voice: CallerVoice, record: Record, usage: dict[str, float], quiet_s: float,
    reply_timeout_s: float, line: CallerLine, held: Callable[[], bool] = lambda: False,
) -> None:  # fmt: skip
    runner = WorkerRunner(handle_sigint=False)
    await runner.add_workers(worker)
    task = asyncio.create_task(runner.run())
    mic = Microphone(worker, line)
    mic_task: asyncio.Task[None] | None = None
    try:
        await asyncio.sleep(0.05)
        mic_task = asyncio.create_task(mic.run())
        await transport._call_event_handler("on_client_connected", None)
        last_heard = time.monotonic()

        def quiet() -> bool:
            return turn_over(output, last_heard, quiet_s, held, time.monotonic())

        await _wait(lambda: bool(output.audio_times), reply_timeout_s, held)  # the greeting
        for step in s.caller:
            if task.done():
                break
            kind, text = next(iter(step.items()))
            if kind == "pause":  # a fake-run timing step (D78), not a line to speak
                await asyncio.sleep(float(text))
                continue
            if kind == "hear_resumed":  # fake-run Flux shape "Stop. | Stop. We": say the whole
                text = str(text).split("|", 1)[-1].strip()
            if kind == "interrupt":  # barge in once the agent is talking again
                await _wait(lambda: output.busy, reply_timeout_s, held)
            else:
                await _wait(quiet, reply_timeout_s * 2, held)
            audio = line.prepare(await voice.synthesize(str(text)))
            usage["caller_tts_chars"] += len(str(text))
            replies_before = len(output.audio_times)
            record.caller_said.append((time.monotonic(), str(text)))
            mic.say(audio)
            await mic.finished.wait()
            spoke_at = time.monotonic()
            replied = partial(_more, output.audio_times, replies_before)
            if await _wait(replied, reply_timeout_s, held):
                record.response_ms.append((output.audio_times[replies_before] - spoke_at) * 1000)
            last_heard = time.monotonic()
        await _wait(quiet, reply_timeout_s * 2, held)
    finally:
        record.ended = task.done()
        if mic_task:
            mic_task.cancel()
        if not task.done():
            await worker.cancel()
        await task


def _more(items: list[float], n: int) -> bool:
    return len(items) > n


def _ttfa_from_logs(lines: list[str]) -> list[float]:
    """Time to first audio per turn, from the production latency observer's `turn timing` lines."""
    out = []
    for line in lines:
        entry = json.loads(line)
        if entry.get("msg") == "turn timing":
            ttfa = entry.get("ttfa_ms")
            if ttfa is not None:
                out.append(float(ttfa))
    return out


def budget(d: Deployment) -> tuple[int, int]:
    b = d.latency_budget
    return b.time_to_first_audio_p50_ms, b.time_to_first_audio_p95_ms
