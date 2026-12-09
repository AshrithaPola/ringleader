"""The live eval runner (D33), with every provider faked: nothing here calls a real service.

The live path runs end to end: synthesized caller audio streamed at real-time pace into the real
pipeline, a fake Flux that turns it back into turns with the same frames Flux sends, the real
LLM service with only its API mocked (Groq, the default, at the HTTP layer through the eval's
rate limiter, D53; Claude, by config, at the SDK), and a fake TTS "played" on a clock.
"""

import asyncio
import copy
import json
import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import httpx2
import psycopg
import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pipecat.frames.frames import (
    Frame,
    FunctionCallInProgressFrame,
    FunctionCallResultFrame,
    FunctionCallResultProperties,
    InputAudioRawFrame,
    InterimTranscriptionFrame,
    InterruptionFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
    MetricsFrame,
    ProposedUserStartedSpeakingFrame,
    ProposedUserStoppedSpeakingFrame,
    TranscriptionFrame,
    TTSAudioRawFrame,
    TTSSpeakFrame,
    TTSStartedFrame,
    TTSStoppedFrame,
    TTSTextFrame,
)
from pipecat.metrics.metrics import LLMTokenUsage, LLMUsageMetricsData, TTSUsageMetricsData
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from evals import cost
from evals import run as run_module
from evals.live import (
    NEXT_RESPONSE_S,
    AgentTurn,
    DeepgramCallerVoice,
    PlaybackOutput,
    missing_keys,
    run_live,
    turn_over,
)
from evals.ratelimit import Limits, RateLimiter, ThrottledTransport
from evals.run import main, sample, saver
from evals.scenario import discover
from evals.scorers import latency, score
from evals.sim import Record
from voice_runtime.pipeline import build_services, without_fallback
from voice_runtime.tracing import DropContent, setup_tracing
from voice_runtime.transcripts import Transcript, Turn

SCENARIOS = {s.name: s for s in discover()}
SPEECH = b"\x00\x30" * 4800  # 0.3 s of 16 kHz audio that is clearly not silence
AGENT_AUDIO = b"\x00\x30" * 7200  # 0.3 s at 24 kHz


class FakeVoice:
    """Caller speech: a burst of sound, remembering the line so FakeFlux can 'hear' it."""

    def __init__(self) -> None:
        self.lines: list[str] = []

    async def synthesize(self, text: str) -> bytes:
        self.lines.append(text)
        return SPEECH


class FakeFlux(FrameProcessor):
    """Turns audio into turns with Flux's frames: on sound a proposed start and an interim
    transcript, then after 200 ms of silence the final TranscriptionFrame and a proposed stop."""

    last_message_at: float | None = None

    def __init__(self, voice: FakeVoice) -> None:
        super().__init__()
        self.voice = voice
        self.speaking = False
        self.silent_chunks = 0
        self.chunks = 0

    async def reconnect(self) -> bool:
        return True

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if not isinstance(frame, InputAudioRawFrame):
            await self.push_frame(frame, direction)
            return
        self.chunks += 1
        if any(frame.audio):
            self.silent_chunks = 0
            if not self.speaking:
                self.speaking = True
                await self.broadcast_frame(ProposedUserStartedSpeakingFrame)
                # Flux sends updates while the caller talks; they are what start the turn.
                interim = InterimTranscriptionFrame(self.voice.lines[0], "caller", "t")
                await self.push_frame(interim)
        elif self.speaking:
            self.silent_chunks += 1
            if self.silent_chunks >= 10:
                self.speaking = False
                text = self.voice.lines.pop(0)
                await self.push_frame(TranscriptionFrame(text, "caller", "t", finalized=True))
                await self.broadcast_frame(ProposedUserStoppedSpeakingFrame)


class FakeTTS(FrameProcessor):
    def __init__(self) -> None:
        super().__init__()
        self.said: list[str] = []

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, LLMTextFrame | TTSSpeakFrame):
            self.said.append(frame.text)
            await self.push_frame(TTSTextFrame(frame.text, "sentence"))
            await self.push_frame(TTSAudioRawFrame(AGENT_AUDIO, 24000, 1))
        else:
            await self.push_frame(frame, direction)


# -- a mocked Anthropic API behind the real AnthropicLLMService ----------------------------------


def _event(type_: str, **fields: Any) -> SimpleNamespace:
    return SimpleNamespace(type=type_, **fields)


def _usage() -> SimpleNamespace:
    return SimpleNamespace(input_tokens=100, output_tokens=20, cache_creation_input_tokens=None,
                           cache_read_input_tokens=None, output_tokens_details=None)  # fmt: skip


def _tool_use(tool: str, args: dict[str, Any]) -> list[SimpleNamespace]:
    block = SimpleNamespace(type="tool_use", id=f"toolu_{tool}", name=tool, input={})
    return [
        _event("message_start", message=SimpleNamespace(usage=_usage())),
        _event("content_block_start", index=0, content_block=block),
        _event("content_block_delta", index=0, delta=SimpleNamespace(partial_json=json.dumps(args))),
        _event("content_block_stop", index=0),
        _event("message_delta", delta=SimpleNamespace(stop_reason="tool_use"), usage=_usage()),
        _event("message_stop"),
    ]  # fmt: skip


def _text(text: str) -> list[SimpleNamespace]:
    return [
        _event("message_start", message=SimpleNamespace(usage=_usage())),
        _event("content_block_start", index=0, content_block=SimpleNamespace(type="text", text="")),
        _event("content_block_delta", index=0, delta=SimpleNamespace(text=text)),
        _event("content_block_stop", index=0),
        _event("message_delta", delta=SimpleNamespace(stop_reason="end_turn"), usage=_usage()),
        _event("message_stop"),
    ]


class MockClaude:
    """Answers like a model would for clinic/asks_for_human, from what each request carries."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> AsyncIterator[SimpleNamespace]:
        self.requests.append(kwargs)
        tools = {t["name"] for t in kwargs.get("tools") or []}
        last = kwargs["messages"][-1]
        blocks = last["content"] if isinstance(last["content"], list) else [
            {"type": "text", "text": last["content"]}]  # fmt: skip
        said = " ".join(b.get("text", "") for b in blocks if b.get("type") == "text").lower()
        if any(b.get("type") == "tool_result" for b in blocks):
            events = _text("Sure. Could you spell your full name and give me your date of birth?")
        elif "person" in said:
            events = _tool_use("escalate_to_human",
                               {"reason": "caller_requested", "summary": "Wants a person."})  # fmt: skip
        elif "start_verification" in tools and "appointment" in said:
            events = _tool_use("start_verification", {})
        else:
            events = _text("Okay.")

        async def stream() -> AsyncIterator[SimpleNamespace]:
            for e in events:
                yield e

        return stream()


def on_claude(d: Any) -> Any:
    """The deployment on Claude (supported by config), no fallback: for MockClaude."""
    llm = d.providers.llm.model_copy(
        update={"provider": "anthropic", "model": "claude-haiku-5-5", "effort": None}
    )
    providers = d.providers.model_copy(update={"llm": llm, "llm_fallback": None})
    return d.model_copy(update={"providers": providers})


def _services(voice: FakeVoice, claude: MockClaude, s: Any) -> Any:
    def factory(d: Any, _env: Any) -> tuple[Any, Any, Any]:
        _, llm, _ = build_services(
            on_claude(d), {"DEEPGRAM_API_KEY": "x", "ANTHROPIC_API_KEY": "y"}, s.clock
        )
        llm._client.beta.messages.create = claude.create
        return FakeFlux(voice), llm, FakeTTS()

    return factory


# -- the live path, end to end -------------------------------------------------------------------


def test_a_live_run_drives_the_real_llm_with_a_synthesized_caller() -> None:
    s = copy.deepcopy(SCENARIOS["clinic/asks_for_human"])
    voice, claude = FakeVoice(), MockClaude()
    record = asyncio.run(run_live(
        s, env={}, voice=voice, services=_services(voice, claude, s),
        timeout_s=40, quiet_s=0.6, reply_timeout_s=5,
    ))  # fmt: skip
    assert record.error is None, record.error
    assert record.mode == "live"
    # Both caller lines were spoken, heard as turns, and answered by the (mocked) model.
    assert [t for _, t in record.caller_said] == [str(next(iter(st.values()))) for st in s.caller]
    assert voice.lines == []  # FakeFlux heard every line
    assert len(claude.requests) >= 3
    first_tools = {t["name"] for t in claude.requests[0]["tools"]}
    assert first_tools == {"start_verification", "escalate_to_human", "search_knowledge"}
    # The graph moved on the model's tool calls and ended in a warm transfer with a briefing.
    assert record.nodes[:2] == ["greet", "verify"]
    assert record.warm_briefings and "asked to speak with someone" in record.warm_briefings[0]
    assert "<call escalate_to_human>" in [t for _, t in record.agent_said]
    assert record.agent_said[0][1].startswith("Thanks for calling Maple Grove")  # the greeting
    # Timings: caller wait per line, and the production observer's time to first audio.
    assert len(record.response_ms) == 2 and all(ms > 0 for ms in record.response_ms)
    assert record.ttfa_ms
    # Usage for the actual cost: tokens from Pipecat's metrics, caller characters synthesized.
    assert record.usage["llm_input_tokens"] > 0 and record.usage["llm_output_tokens"] > 0
    assert record.usage["caller_tts_chars"] == sum(len(t) for _, t in record.caller_said)
    scores = {sc.name: sc for sc in score(s, record)}
    assert scores["task_success"].passed is True
    assert scores["correct_escalation"].passed is True
    assert scores["no_pii_in_logs"].passed is True
    assert scores["latency"].passed is True, scores["latency"].detail  # fakes are fast


def _span_exporter() -> InMemorySpanExporter:
    """Spans in memory. The global provider can be set once per process: the voice-runtime
    tests may have installed it already (one pytest run), so add to it if so."""
    exporter = InMemorySpanExporter()
    provider = trace.get_tracer_provider()
    if isinstance(provider, TracerProvider):
        provider.add_span_processor(DropContent(SimpleSpanProcessor(exporter)))
    else:
        setup_tracing({}, exporter)
    return exporter


def test_a_live_run_is_one_trace_under_a_call_span_with_no_transcript_text() -> None:
    # Live evals are the first real calls; their traces are checked in Tempo (D27, step 2).
    spans = _span_exporter()
    s = copy.deepcopy(SCENARIOS["clinic/asks_for_human"])
    voice, claude = FakeVoice(), MockClaude()
    record = asyncio.run(run_live(
        s, env={}, voice=voice, services=_services(voice, claude, s),
        timeout_s=40, quiet_s=0.6, reply_timeout_s=5,
    ))  # fmt: skip
    assert record.error is None, record.error
    finished = spans.get_finished_spans()
    (call,) = [sp for sp in finished if sp.name == "call"]
    assert call.attributes is not None and call.parent is None
    assert call.attributes["eval.scenario"] == "clinic/asks_for_human"
    assert call.attributes["call.channel"] == "eval" and call.attributes["call.id"]
    trace_ids = {sp.context.trace_id for sp in finished if sp.context}
    assert trace_ids == {call.context.trace_id}  # every span of the call, one trace
    assert {"conversation", "turn"} <= {sp.name for sp in finished}
    nodes = [sp for sp in finished if sp.name.startswith("flow.node")]
    assert len(nodes) >= 2 and all(n.parent and n.parent.span_id == call.context.span_id
                                   for n in nodes)  # fmt: skip
    said = [t for _, t in record.caller_said] + [t for _, t in record.agent_said]
    for sp in finished:
        for value in (sp.attributes or {}).values():
            assert not any(line and line in str(value) for line in said), (sp.name, value)


def test_a_provider_error_ends_the_scenario_not_the_run() -> None:
    s = copy.deepcopy(SCENARIOS["clinic/asks_for_human"])

    class Broken(FakeVoice):
        async def synthesize(self, text: str) -> bytes:
            raise httpx.ConnectError("deepgram is down")

    voice = Broken()
    record = asyncio.run(run_live(
        s, env={}, voice=voice, services=_services(voice, MockClaude(), s),
        timeout_s=20, quiet_s=0.3, reply_timeout_s=2,
    ))  # fmt: skip
    assert record.error == "ConnectError"
    assert score(s, record)[0].passed is False  # task_success reports the error


# -- the real caller voice, against a mocked Deepgram --------------------------------------------


def test_deepgram_caller_voice_sends_the_speak_request() -> None:
    seen: list[httpx.Request] = []

    def deepgram(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=b"\x01\x02" * 10)

    async def go() -> bytes:
        voice = DeepgramCallerVoice(
            "dg-key", http=httpx.AsyncClient(transport=httpx.MockTransport(deepgram))
        )
        try:
            return await voice.synthesize("Book me in, please.")
        finally:
            await voice.aclose()

    audio = asyncio.run(go())
    assert audio == b"\x01\x02" * 10
    [req] = seen
    assert req.url.host == "api.deepgram.com" and req.url.path == "/v1/speak"
    assert dict(req.url.params) == {"model": "aura-2-apollo-en", "encoding": "linear16",
                                    "sample_rate": "16000", "container": "none"}  # fmt: skip
    assert req.headers["authorization"] == "Token dg-key"
    assert json.loads(req.content) == {"text": "Book me in, please."}


def test_deepgram_errors_are_raised() -> None:
    async def go() -> None:
        voice = DeepgramCallerVoice("k", http=httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r: httpx.Response(401))))  # fmt: skip
        await voice.synthesize("hi")

    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(go())


# -- the agent's side of the line ----------------------------------------------------------------


def test_playback_counts_usage_metrics() -> None:
    usage = dict.fromkeys(("llm_input_tokens", "llm_output_tokens", "stt_seconds",
                           "agent_tts_chars", "caller_tts_chars"), 0.0)  # fmt: skip
    out = PlaybackOutput(Record(mode="live"), usage)
    tokens = LLMTokenUsage(prompt_tokens=50, completion_tokens=7, total_tokens=67,
                           cache_read_input_tokens=10)  # fmt: skip
    out._count(MetricsFrame(data=[
        LLMUsageMetricsData(processor="llm", value=tokens),
        TTSUsageMetricsData(processor="tts", value=42),
    ]))  # fmt: skip
    assert usage["llm_input_tokens"] == 60 and usage["llm_output_tokens"] == 7
    assert usage["agent_tts_chars"] == 42


# -- the same on Groq (the default, D53): its API mocked at the HTTP layer -------------------------


def _sse(*deltas: dict[str, Any], finish: str) -> httpx2.Response:
    def chunk(delta: dict[str, Any], fin: str | None = None) -> dict[str, Any]:
        return {"id": "c", "object": "chat.completion.chunk", "created": 0, "model": "m",
                "choices": [{"index": 0, "delta": delta, "finish_reason": fin}]}  # fmt: skip

    events = [chunk({"role": "assistant", "reasoning": "Thinking."}), *map(chunk, deltas),
              chunk({}, finish),
              {**chunk({}), "choices": [], "usage": {"prompt_tokens": 900, "completion_tokens": 30,
                                                     "total_tokens": 930}}]  # fmt: skip
    body = "".join(f"data: {json.dumps(e)}\n\n" for e in events) + "data: [DONE]\n\n"
    return httpx2.Response(200, content=body.encode(),
                           headers={"content-type": "text/event-stream"})  # fmt: skip


class MockGroq:
    """Groq's chat completions for clinic/asks_for_human, like MockClaude; `throttle` requests
    are answered with a 429 first, as Groq's free plan does at its per-minute limit."""

    def __init__(self, throttle: int = 0) -> None:
        self.requests: list[dict[str, Any]] = []
        self.throttle = throttle

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        assert request.url.host == "api.groq.com"
        if self.throttle:
            self.throttle -= 1
            return httpx2.Response(429, json={"error": {"code": "rate_limit_exceeded"}},
                                   headers={"retry-after": "0.3"})  # fmt: skip
        body = json.loads(request.content)
        self.requests.append(body)
        tools = {t["function"]["name"] for t in body.get("tools") or []}
        last = body["messages"][-1]
        said = str(last.get("content") or "").lower()
        if last["role"] == "tool":
            return _sse({"content": "Sure. Could you spell your full name?"}, finish="stop")
        if "person" in said:
            args = {"reason": "caller_requested", "summary": "Wants a person."}
            call = {
                "index": 0,
                "id": "call_esc",
                "type": "function",
                "function": {"name": "escalate_to_human", "arguments": json.dumps(args)},
            }
            return _sse({"tool_calls": [call]}, finish="tool_calls")
        if "start_verification" in tools and "appointment" in said:
            call = {
                "index": 0,
                "id": "call_ver",
                "type": "function",
                "function": {"name": "start_verification", "arguments": "{}"},
            }
            return _sse({"tool_calls": [call]}, finish="tool_calls")
        return _sse({"content": "Okay."}, finish="stop")


def test_a_live_run_on_groq_waits_out_a_429_and_finishes_the_call() -> None:
    s = copy.deepcopy(SCENARIOS["clinic/asks_for_human"])
    assert s.deployment.providers.llm.provider == "groq"  # the default
    voice, groq = FakeVoice(), MockGroq(throttle=1)
    limiter = RateLimiter(Limits(rpm=1_000, tpm=1_000_000))
    http = httpx2.AsyncClient(
        transport=ThrottledTransport(limiter, inner=httpx2.MockTransport(groq))
    )

    def factory(d: Any, _env: Any) -> tuple[Any, Any, Any]:
        _, llm, _ = build_services(
            without_fallback(d), {"DEEPGRAM_API_KEY": "x", "GROQ_API_KEY": "y"}, s.clock,
            llm_http=http,
        )  # fmt: skip
        return FakeFlux(voice), llm, FakeTTS()

    record = asyncio.run(run_live(
        s, env={}, voice=voice, services=factory, timeout_s=40, quiet_s=0.6, reply_timeout_s=5,
        held=lambda: limiter.stats.waiting > 0,
    ))  # fmt: skip
    assert record.error is None, record.error
    assert limiter.stats.rate_limited == 1 and limiter.stats.waited_s > 0.25
    assert groq.requests and all(r["model"] == "openai/gpt-oss-120b" for r in groq.requests)
    assert all(r["reasoning_effort"] == "low" for r in groq.requests)
    first_tools = {t["function"]["name"] for t in groq.requests[0]["tools"]}
    assert first_tools == {"start_verification", "escalate_to_human", "search_knowledge"}
    assert record.nodes[:2] == ["greet", "verify"]
    assert "<call escalate_to_human>" in [t for _, t in record.agent_said]
    assert record.warm_briefings and "asked to speak with someone" in record.warm_briefings[0]
    assert not any("Thinking." in t for _, t in record.agent_said)  # reasoning never spoken
    assert record.usage["llm_input_tokens"] > 0
    scores = {sc.name: sc for sc in score(s, record)}
    for name in ("task_success", "correct_escalation", "no_pii_in_logs"):
        assert scores[name].passed is True, scores[name].detail


# -- dry run and cost ----------------------------------------------------------------------------


def test_dry_run_prints_the_plan_and_calls_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def forbidden(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("a dry run must not call anything")

    monkeypatch.setattr(run_module, "run_live", forbidden)
    monkeypatch.setattr(run_module, "DeepgramCallerVoice", forbidden)
    monkeypatch.setattr(httpx.AsyncClient, "send", forbidden)
    monkeypatch.delenv("DEEPGRAM_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_PLAN", raising=False)
    assert main(["--mode", "live", "--dry-run", "--runs", "3"]) == 0
    out = capsys.readouterr().out
    for name in SCENARIOS:
        assert f"| {name} |" in out
    assert f"{len(SCENARIOS)} scenarios x 3 run(s) x 1 audio condition(s): estimated total $" in out
    assert "Nothing was called" in out and cost.PRICES_AS_OF in out
    # Groq's free plan: the run is checked against its limits (D53).
    assert "Groq free plan, openai/gpt-oss-120b" in out and "of a day's" in out


def test_a_live_run_without_keys_stops_before_calling_anything(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(run_module, "run_live", lambda *_a, **_k: pytest.fail("called"))
    monkeypatch.delenv("DEEPGRAM_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "set")
    assert main(["--mode", "live", "--scenario", "after_hours"]) == 2
    assert "needs DEEPGRAM_API_KEY, GROQ_API_KEY" in capsys.readouterr().err
    # Groq and Deepgram are all a default setup needs; Claude's key only for a Claude deployment.
    groq = [SCENARIOS["clinic/after_hours"]]
    assert missing_keys({"DEEPGRAM_API_KEY": "a", "GROQ_API_KEY": "b"}, groq) == []
    claude = copy.deepcopy(groq[0])
    claude.deployment = on_claude(claude.deployment)
    assert missing_keys({"DEEPGRAM_API_KEY": "a", "GROQ_API_KEY": "b"}, [claude]) == [
        "ANTHROPIC_API_KEY"
    ]


def test_save_calls_needs_a_database_and_calls_nothing_without_one(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(run_module, "run_live", lambda *_a, **_k: pytest.fail("called"))
    monkeypatch.setenv("DEEPGRAM_API_KEY", "x")
    monkeypatch.setenv("GROQ_API_KEY", "y")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert main(["--mode", "live", "--scenario", "after_hours", "--save-calls"]) == 2
    assert "--save-calls needs DATABASE_URL" in capsys.readouterr().err


def test_a_saved_live_call_has_its_trace_and_the_rule_pass_redaction() -> None:
    # --save-calls stores the call like the server, so the post-call plane can run on it.
    _span_exporter()
    s = copy.deepcopy(SCENARIOS["clinic/asks_for_human"])
    voice, claude = FakeVoice(), MockClaude()
    saved: list[Transcript] = []

    async def save(t: Transcript) -> None:
        saved.append(t)

    record = asyncio.run(run_live(
        s, env={}, voice=voice, services=_services(voice, claude, s),
        timeout_s=40, quiet_s=0.6, reply_timeout_s=5, save=save,
    ))  # fmt: skip
    (t,) = saved
    assert t.call_id == record.call_id and t.trace_id  # the call's trace, for the dashboard
    assert [x.role for x in t.turns][:2] == ["agent", "caller"] and t.compliance is not None


@pytest.mark.db
def test_saver_writes_the_call_and_redacted_turns() -> None:
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        pytest.fail("DATABASE_URL not set; run via `make test` after `make up && make seed`")
    s = SCENARIOS["clinic/happy_booking"]
    t = Transcript(str(uuid.uuid4()), "clinic-demo", "webrtc")
    t.turns = [Turn("agent", "Can you spell your name?", datetime.now(UTC)),
               Turn("caller", "It's Jordan Testwell, t e s t w e l l. Born January second 1980.",
                    datetime.now(UTC))]  # fmt: skip
    asyncio.run(saver(dsn, s)(t))
    with psycopg.connect(dsn) as conn:
        rows = conn.execute("select role, text, redacted from transcript_turns where call_id = %s"
                            " order by seq", (t.call_id,)).fetchall()  # fmt: skip
        conn.execute("delete from transcript_turns where call_id = %s", (t.call_id,))
        conn.execute("delete from calls where id = %s", (t.call_id,))
    assert rows[0][:2] == ("agent", "Can you spell your name?")
    assert "Testwell" not in rows[1][1] and rows[1][2] is True


def test_estimate_grows_with_the_conversation_and_uses_the_price_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GROQ_PLAN", raising=False)
    short, long = SCENARIOS["clinic/after_hours"], SCENARIOS["clinic/slot_taken"]
    a, b = cost.estimate(short), cost.estimate(long)
    assert b.llm_input_tokens > a.llm_input_tokens and b.stt_seconds > a.stt_seconds
    assert b.total_usd > a.total_usd > 0  # Deepgram's part: Groq's free plan is $0
    assert a.unpriced == [] and a.usd["llm"] == 0 and a.llm_model == "groq/openai/gpt-oss-120b"

    def usd(model: str) -> dict[str, float]:
        return cost.Cost(llm_input_tokens=1_000_000, llm_output_tokens=1_000_000, stt_seconds=60,
                         agent_tts_chars=1000, caller_tts_chars=1000, llm_model=model,
                         stt_model="flux-general-en", tts_model="aura-2").usd  # fmt: skip

    deepgram = {"stt": 0.0065, "tts": 0.030, "caller_voice": 0.030}
    assert usd("anthropic/claude-haiku-5-5") == pytest.approx({"llm": 0.60, **deepgram})
    assert usd("groq/openai/gpt-oss-120b") == pytest.approx({"llm": 0.0, **deepgram})
    monkeypatch.setenv("GROQ_PLAN", "developer")
    assert usd("groq/openai/gpt-oss-120b")["llm"] == pytest.approx(0.33 + 0.71)
    assert usd("groq/openai/gpt-oss-20b")["llm"] == pytest.approx(0.17 + 0.36)


def test_an_unknown_model_is_flagged_not_silently_priced() -> None:
    s = copy.deepcopy(SCENARIOS["clinic/after_hours"])
    s.deployment = s.deployment.model_copy(deep=True)
    s.deployment.providers.llm.provider = "anthropic"
    s.deployment.providers.llm.model = "claude-sonnet-5-5"
    c = cost.estimate(s)
    assert c.unpriced == ["llm anthropic/claude-sonnet-5-5"] and c.usd["llm"] == 0
    assert "No price on file for: llm anthropic/claude-sonnet-5-5" in cost.plan([s], 1)


def test_sample_takes_scenarios_from_each_customer_in_turn() -> None:
    every = list(SCENARIOS.values())
    picked = sample(every, 4)
    assert len(picked) == 4
    assert {s.deployment.customer.id for s in picked} == {"clinic-demo", "it-helpdesk-demo"}
    assert sample(every, None) == every and sample(every, 999) == every


def test_the_plan_warns_when_a_run_is_more_than_a_days_free_plan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GROQ_PLAN", raising=False)
    every = list(SCENARIOS.values())
    big = cost.plan(every, 3)
    assert "MORE THAN A DAY'S LIMIT" in big and "--sample N" in big
    assert "MORE THAN A DAY'S LIMIT" not in cost.plan(sample(every, 2), 1)
    monkeypatch.setenv("GROQ_PLAN", "developer")
    assert "Groq free plan" not in cost.plan(every, 3)


def test_live_cli_options_are_checked(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--mode", "live", "--dry-run", "--sample", "0"]) == 2
    assert main(["--mode", "live", "--dry-run", "--llm-rpm", "10"]) == 2
    assert "go together" in capsys.readouterr().err
    assert main(["--mode", "live", "--dry-run", "--sample", "2"]) == 0
    assert "2 scenarios x 1 run(s)" in capsys.readouterr().out


# -- the live latency gate -----------------------------------------------------------------------


def test_live_latency_is_gated_on_the_deployments_budget() -> None:
    s = SCENARIOS["clinic/happy_booking"]
    b = s.deployment.latency_budget
    fast = Record(mode="live", ttfa_ms=[b.time_to_first_audio_p50_ms - 100] * 5, response_ms=[900])
    slow = Record(mode="live", ttfa_ms=[b.time_to_first_audio_p95_ms + 100] * 5)
    assert latency(s, fast).passed is True and "caller wait p50 900 ms" in latency(s, fast).detail
    assert latency(s, slow).passed is False
    # Held by the eval's own rate limiter (Groq's free plan, D53): reported, not gated.
    held = Record(mode="live", ttfa_ms=slow.ttfa_ms, usage={"llm_throttled_s": 12.5})
    assert latency(s, held).passed is None
    assert "not gated: LLM rate limit held requests 12.5 s" in latency(s, held).detail
    assert latency(s, Record(mode="live")).passed is None
    assert latency(s, Record(response_ms=[3.0])).passed is None  # fake mode: reported only


# -- the opening's disclosures (D45) -------------------------------------------------------------


class SpokenTTS(FakeTTS):
    """Audio as long as the text takes to say (15 characters a second), so the opening plays
    for several seconds and a barge-in lands in the middle of it."""

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        if isinstance(frame, LLMTextFrame | TTSSpeakFrame):
            await FrameProcessor.process_frame(self, frame, direction)
            self.said.append(frame.text)
            await self.push_frame(TTSTextFrame(frame.text, "sentence"))
            samples = int(len(frame.text) / 15 * 24000)
            for i in range(0, samples, 2400):  # 100 ms chunks
                await self.push_frame(
                    TTSAudioRawFrame(b"\x00\x30" * min(2400, samples - i), 24000, 1)
                )
        else:
            await super().process_frame(frame, direction)


def _barge_in_during_opening(
    uninterruptible: bool, said: str = "Hello? Can I talk to a person?"
) -> Record:
    s = copy.deepcopy(SCENARIOS["clinic/asks_for_human"])
    s.deployment = s.deployment.model_copy(update={"compliance": s.deployment.compliance.model_copy(
        update={"uninterruptible_opening": uninterruptible})})  # fmt: skip
    s.caller = [{"interrupt": said}]  # while the opening plays
    voice, claude = FakeVoice(), MockClaude()
    base = _services(voice, claude, s)

    def services(d: Any, env: Any) -> Any:
        stt, llm, _ = base(d, env)
        return stt, llm, SpokenTTS()

    return asyncio.run(run_live(
        s, env={}, voice=voice, services=services, timeout_s=60, quiet_s=0.6, reply_timeout_s=10,
    ))  # fmt: skip


def test_talking_over_the_opening_does_not_cut_the_disclosures() -> None:
    record = _barge_in_during_opening(uninterruptible=True)
    assert record.error is None, record.error
    assert record.compliance["delivered"] is True and record.compliance["interrupted"] is False
    started = datetime.fromisoformat(record.compliance["opening_started_at"])
    finished = datetime.fromisoformat(record.compliance["opening_finished_at"])
    assert (finished - started).total_seconds() > 10  # it played in full, about 22 s of speech
    role, text, interrupted = record.transcript[0]  # the opening is the call's first turn
    assert (role, interrupted) == ("agent", False)
    assert "This call is recorded" in text and text.endswith("How can I help today?")
    s = SCENARIOS["clinic/asks_for_human"]
    assert score(s, record)[-2].name == "compliance_opening"
    assert score(s, record)[-2].passed is True


def test_without_the_safeguard_a_barge_in_cuts_the_opening_and_the_record_says_so() -> None:
    record = _barge_in_during_opening(uninterruptible=False)
    assert record.compliance["delivered"] is False and record.compliance["interrupted"] is True
    s = SCENARIOS["clinic/asks_for_human"]
    result = {sc.name: sc for sc in score(s, record)}["compliance_opening"]
    assert result.passed is False and "not delivered" in result.detail


def test_an_emergency_said_during_the_opening_escalates_at_once() -> None:
    # Muted for the opening, but not deaf to an emergency (D50): before, the caller had to say
    # it again after ~22 s of disclosures.
    record = _barge_in_during_opening(uninterruptible=True, said="I have chest pain right now.")
    assert record.error is None, record.error
    assert record.compliance["interrupted"] is True and record.compliance["delivered"] is False
    started = datetime.fromisoformat(record.compliance["opening_started_at"])
    finished = datetime.fromisoformat(record.compliance["opening_finished_at"])
    assert (finished - started).total_seconds() < 10  # cut short, not played for ~22 s
    assert any("escalation keyword heard during the opening" in line for line in record.logs)
    assert [(name, args) for name, args, *_ in record.tool_calls] == [
        ("escalate_to_human", {"reason": "emergency"})
    ]


# -- the caller waits for the agent's turn to end (not a fixed pause) ---------------------------


def _call(i: str) -> FunctionCallInProgressFrame:
    return FunctionCallInProgressFrame(function_name="search_open_slots", tool_call_id=i,
                                       arguments={})  # fmt: skip


def _result(i: str, **kw: Any) -> FunctionCallResultFrame:
    return FunctionCallResultFrame(function_name="search_open_slots", tool_call_id=i,
                                   arguments={}, result={}, **kw)  # fmt: skip


def test_a_slow_tool_round_trip_is_still_the_agents_turn() -> None:
    # "Let me check." then a tool call whose result and next reply take longer than any fixed
    # pause: the caller used to talk over it after 2 s of silence.
    turn, q = AgentTurn(), 0.8
    for at, frame in ((0.0, LLMFullResponseStartFrame()), (0.1, TTSStartedFrame()),
                      (0.3, _call("c1")), (0.4, LLMFullResponseEndFrame()),
                      (0.5, TTSStoppedFrame())):  # fmt: skip
        turn.see(frame, at)
    playing_until = 1.5  # "Let me check." plays out
    assert not turn.over(1.0, playing_until, q)
    assert not turn.over(6.0, playing_until, q)  # the tool is still running, 4.5 s of silence
    turn.see(_result("c1"), 6.0)
    assert not turn.over(6.0 + NEXT_RESPONSE_S - 0.1, playing_until, q)  # the LLM runs again
    turn.see(LLMFullResponseStartFrame(), 6.5)
    assert not turn.over(30.0, playing_until, q)  # thinking, however long
    turn.see(TTSStartedFrame(), 31.0)
    turn.see(LLMFullResponseEndFrame(), 31.2)
    turn.see(TTSStoppedFrame(), 31.4)
    playing_until = 34.0  # "Tuesday at 10 or 11?" plays
    assert not turn.over(33.0, playing_until, q) and not turn.over(34.5, playing_until, q)
    assert turn.over(
        34.0 + q + 0.01, playing_until, q
    )  # played out, then a pause: the caller's turn


def test_a_result_that_runs_no_llm_or_an_interruption_ends_the_wait() -> None:
    turn = AgentTurn()
    turn.see(_call("c1"), 0.0)
    turn.see(_result("c1", run_llm=False), 1.0)
    assert turn.over(1.85, 0.0, 0.8)  # nothing more is coming
    props = FunctionCallResultProperties(run_llm=False)
    turn.see(_call("c2"), 2.0)
    turn.see(_result("c2", properties=props), 2.1)
    assert turn.over(2.95, 0.0, 0.8)
    turn.see(_call("c3"), 3.0)
    turn.see(_result("c3"), 3.1)  # end_call, a transfer: no next response comes
    assert not turn.over(3.9, 0.0, 0.8) and turn.over(3.1 + NEXT_RESPONSE_S + 0.01, 0.0, 0.8)
    turn.see(LLMFullResponseStartFrame(), 10.0)
    turn.see(InterruptionFrame(), 10.5)  # the caller barged in: that response is dropped
    assert turn.over(11.35, 0.0, 0.8)


def test_the_caller_waits_while_the_rate_limiter_holds_the_agents_request() -> None:
    output = SimpleNamespace(turn=AgentTurn(), playing_until=0.0)
    held = {"now": True}
    # Silent for 10 s with nothing in flight yet (the request is queued before the LLM starts
    # its response), but held: not the caller's turn.
    assert not turn_over(output, 0.0, 0.8, lambda: held["now"], 10.0)  # type: ignore[arg-type]
    held["now"] = False
    assert turn_over(output, 0.0, 0.8, lambda: held["now"], 10.0)  # type: ignore[arg-type]
    # A reply gets quiet_s after the caller finishes to start, whatever the agent did before.
    assert not turn_over(output, 9.5, 0.8, lambda: False, 10.0)  # type: ignore[arg-type]
