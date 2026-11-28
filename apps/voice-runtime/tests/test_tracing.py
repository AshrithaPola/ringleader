"""One trace per call (D27), checked with the in-memory exporter from conftest.py."""

import asyncio
import json
import uuid
from typing import Any

import httpx
import pytest
from fakes import FakeSTT, FakeTTS
from loguru import logger
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import Status, StatusCode
from pipecat.frames.frames import LLMContextFrame, LLMMessagesAppendFrame
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import LLMContextAggregatorPair
from pipecat.workers.runner import WorkerRunner
from prometheus_client import REGISTRY
from test_flows import CLINIC, HAPPY_BOOKING, FakeGateway, FakeTransport, ScriptedLLM
from test_tools import _text_stream

from voice_runtime.gateway import GatewayClient, GatewaySettings
from voice_runtime.observability import log_line
from voice_runtime.pipeline import build_services, without_fallback
from voice_runtime.session import run_call
from voice_runtime.tracing import tracer


def by_name(spans: InMemorySpanExporter) -> dict[str, list[ReadableSpan]]:
    out: dict[str, list[ReadableSpan]] = {}
    for s in spans.get_finished_spans():
        out.setdefault(s.name, []).append(s)
    return out


def scripted_call(gw: FakeGateway, monkeypatch: pytest.MonkeyPatch, events: Any = None) -> str:
    """A whole booking call through session.run_call (the real entry point), fake services."""
    monkeypatch.delenv("DATABASE_URL", raising=False)
    llm = ScriptedLLM(HAPPY_BOOKING)
    transport = FakeTransport()
    call_id = str(uuid.uuid4())
    client = GatewayClient(
        GatewaySettings("http://gateway.test", "t" * 32),
        call_id,
        http=httpx.AsyncClient(transport=httpx.MockTransport(gw)),
        deployment_id="clinic-demo",
    )

    async def go() -> None:
        task = asyncio.create_task(
            run_call(
                transport, CLINIC, {}, call_id=call_id, channel="webrtc",
                services=lambda _d, _e: (FakeSTT(), llm, FakeTTS()), gateway_client=client,
                events=events,
            )
        )  # fmt: skip
        await asyncio.sleep(0.1)
        await transport._call_event_handler("on_client_connected", None)
        handlers = transport._event_handlers["on_client_connected"].handlers
        fm = next(
            c.cell_contents
            for c in handlers[0].__closure__ or []
            if hasattr(c.cell_contents, "state")
        )
        llm.fm = fm
        for line in ("I'd like to book.", "Yes."):
            await asyncio.sleep(0.3)
            msg = LLMMessagesAppendFrame([{"role": "user", "content": line}], run_llm=True)
            await transport.input().queue_frame(msg)
        await asyncio.wait_for(task, 10)  # the end node ends the call

    asyncio.run(go())
    return call_id


def test_a_call_is_one_trace_with_pipecat_flow_and_tool_spans(
    spans: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw = FakeGateway()
    call_id = scripted_call(gw, monkeypatch)
    named = by_name(spans)
    [call] = named["call"]
    assert call.parent is None
    assert call.attributes == {
        "call.id": call_id,
        "customer.id": "clinic-demo",
        "call.channel": "webrtc",
    }
    trace_id = call.context.trace_id
    # Pipecat's conversation span hangs off our call span.
    [conversation] = named["conversation"]
    assert conversation.parent is not None and conversation.parent.span_id == call.context.span_id
    assert conversation.context.trace_id == trace_id
    # One span per graph node, in order, all children of the call.
    nodes = sorted((s for n, ss in named.items() if n.startswith("flow.node ") for s in ss),
                   key=lambda s: s.start_time or 0)  # fmt: skip
    assert [s.attributes["flow.node"] for s in nodes] == [
        "greet", "verify", "request", "offer_slots", "confirm_booking", "wrap_up", "end",
    ]  # fmt: skip
    assert all(s.parent and s.parent.span_id == call.context.span_id for s in nodes)
    # One span per tool call, in the same trace, with outcome but no arguments.
    tools = [s for n, ss in named.items() if n.startswith("tool ") for s in ss]
    assert sorted(s.name for s in tools) == [
        "tool book_appointment", "tool search_open_slots", "tool verify_caller",
    ]  # fmt: skip
    for s in tools:
        assert s.context.trace_id == trace_id
        assert s.attributes["tool.outcome"] == "ok"
        assert "Testwell" not in json.dumps(dict(s.attributes or {}))


def test_traceparent_carries_the_trace_to_the_gateway(
    spans: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch
) -> None:
    class RecordingGateway(FakeGateway):
        def __init__(self) -> None:
            super().__init__()
            self.headers: list[str] = []

        def __call__(self, request: httpx.Request) -> httpx.Response:
            self.headers.append(request.headers["traceparent"])
            return super().__call__(request)

    gw = RecordingGateway()
    scripted_call(gw, monkeypatch)
    headers = gw.headers
    tools = {s.context.span_id: s for s in spans.get_finished_spans() if s.name.startswith("tool ")}
    [call] = [s for s in spans.get_finished_spans() if s.name == "call"]
    assert headers  # every gateway request carried one
    for h in headers:
        _, trace_id, parent_id, _ = h.split("-")
        assert int(trace_id, 16) == call.context.trace_id
        assert int(parent_id, 16) in tools  # the gateway's span becomes a child of our tool span


def test_tool_and_transfer_metrics(
    spans: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch
) -> None:
    def count(name: str, **labels: str) -> float:
        return REGISTRY.get_sample_value(name, labels) or 0.0

    before = count(
        "ringleader_tool_calls_total", deployment="clinic-demo", tool="verify_caller", outcome="ok"
    )
    scripted_call(FakeGateway(), monkeypatch)
    after = count(
        "ringleader_tool_calls_total", deployment="clinic-demo", tool="verify_caller", outcome="ok"
    )
    assert after == before + 1


def test_llm_spans_come_from_pipecat_under_the_call(spans: InMemorySpanExporter) -> None:
    """The real AnthropicLLMService (API mocked) inside a worker with tracing on."""
    _, llm, _ = build_services(
        without_fallback(CLINIC), {"DEEPGRAM_API_KEY": "x", "ANTHROPIC_API_KEY": "y"}
    )

    async def create(**_: Any) -> Any:
        async def stream() -> Any:
            for e in _text_stream("We're open until five."):
                yield e

        return stream()

    llm._client.beta.messages.create = create  # type: ignore[method-assign]
    context = LLMContext(messages=[{"role": "user", "content": "Hours?"}])
    pair = LLMContextAggregatorPair(context)

    async def go() -> None:
        with tracer().start_as_current_span("call"):
            worker = PipelineWorker(
                Pipeline([pair.user(), llm, pair.assistant()]), idle_timeout_secs=None,
                enable_tracing=True, conversation_id="c1",
            )  # fmt: skip
            runner = WorkerRunner(handle_sigint=False)
            await runner.add_workers(worker)
            task = asyncio.create_task(runner.run())
            await asyncio.sleep(0.05)
            await worker.queue_frame(LLMContextFrame(context))
            await asyncio.sleep(0.5)
            await worker.cancel()
            await task

    asyncio.run(go())
    named = by_name(spans)
    [call] = named["call"]
    llm_spans = [s for n, ss in named.items() if n.startswith("llm") for s in ss]
    assert llm_spans, sorted(named)
    assert all(s.context.trace_id == call.context.trace_id for s in llm_spans)
    # Pipecat records the prompt and the reply on its LLM span; none of it is exported.
    for s in spans.get_finished_spans():
        exported = json.dumps({k: str(v) for k, v in (s.attributes or {}).items()})
        assert "Hours?" not in exported and "open until five" not in exported, s.name
        assert "You are Ava" not in exported, s.name  # the system prompt
    assert llm_spans[0].attributes.get("gen_ai.request.model") == "claude-haiku-5-5"


def test_stt_span_per_caller_turn(spans: InMemorySpanExporter) -> None:
    stt, _, _ = build_services(
        without_fallback(CLINIC), {"DEEPGRAM_API_KEY": "x", "ANTHROPIC_API_KEY": "y"}
    )
    stt.trace_flux_event(json.dumps({"type": "TurnInfo", "event": "StartOfTurn"}))
    stt.trace_flux_event(json.dumps({"type": "TurnInfo", "event": "Update"}))
    stt.trace_flux_event(
        json.dumps({"type": "TurnInfo", "event": "EndOfTurn", "trigger": "model",
                    "end_of_turn_confidence": 0.82, "transcript": "my name is Jordan"})
    )  # fmt: skip
    [span] = by_name(spans)["stt"]
    assert span.attributes == {
        "stt.model": "flux-general-en", "stt.trigger": "model", "stt.end_of_turn_confidence": 0.82,
    }  # fmt: skip
    assert "Jordan" not in json.dumps(dict(span.attributes or {}))


def test_log_lines_carry_the_trace_id(spans: InMemorySpanExporter) -> None:
    lines: list[dict[str, Any]] = []
    sink = logger.add(lambda m: lines.append(log_line(m)))
    try:
        logger.info("outside")
        with tracer().start_as_current_span("call") as span:
            logger.info("inside")
    finally:
        logger.remove(sink)
    outside, inside = lines
    assert "trace_id" not in outside
    assert inside["trace_id"] == format(span.get_span_context().trace_id, "032x")


def test_content_attributes_are_dropped_before_export(spans: InMemorySpanExporter) -> None:
    with tracer().start_as_current_span("tts") as span:
        span.set_attribute("text", "Your appointment is Tuesday, Jordan")
        span.set_attribute("transcript", "my DOB is March 5th 1990")
        span.set_attribute("input", '[{"role": "user", "content": "hi"}]')
        span.set_attribute("gen_ai.system_instructions", "You are Ava")
        span.set_attribute("settings.system_instruction", "You are Ava")
        span.set_attribute("metrics.character_count", 35)
        span.set_attribute("gen_ai.output.type", "speech")
        span.set_attribute("tool.outcome", "ok")
        span.record_exception(ValueError("caller said Jordan Testwell"))
        span.set_status(Status(StatusCode.ERROR, "failed on 'Jordan Testwell'"))
    [exported] = spans.get_finished_spans()
    assert dict(exported.attributes or {}) == {
        "metrics.character_count": 35, "gen_ai.output.type": "speech", "tool.outcome": "ok",
    }  # fmt: skip
    assert [dict(e.attributes or {}) for e in exported.events] == [{"exception.type": "ValueError"}]
    assert exported.status.description is None
