"""Gateway-backed tools with the gateway (httpx.MockTransport) and the LLM (Anthropic stream) mocked."""

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import httpx2
import pytest
from fakes import groq_text, groq_tool_call, groq_transport, on_anthropic
from loguru import logger
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.workers.runner import WorkerRunner

from voice_runtime.config import load_deployment
from voice_runtime.gateway import GatewayClient, GatewaySettings, catalog
from voice_runtime.pipeline import build_services, without_fallback
from voice_runtime.tools import call_tool, llm_parameters

CLINIC = load_deployment(Path(__file__).parents[3] / "deployments/clinic-demo/deployment.yaml")
SETTINGS = GatewaySettings("http://gateway.test", "t" * 32)
CALL = str(uuid.uuid4())
SLOT = str(uuid.uuid4())
APPT = {
    "appointment_id": str(uuid.uuid4()),
    "starts_at": "2030-03-05T10:00:00-05:00",
    "ends_at": "2030-03-05T10:30:00-05:00",
    "provider_name": "Dr. Adaeze Okafor",
    "visit_type": "in_person",
}

Responder = Callable[[httpx.Request], httpx.Response]


class Gateway:
    """Records requests; answers from a queue of responses (or one responder)."""

    def __init__(self, *responses: httpx.Response | Exception) -> None:
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        r = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(r, Exception):
            raise r
        return r

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.requests]

    def client(self) -> GatewayClient:
        return GatewayClient(
            SETTINGS, CALL, http=httpx.AsyncClient(transport=httpx.MockTransport(self))
        )


def ok(body: dict[str, Any]) -> httpx.Response:
    return httpx.Response(200, json=body)


def refused(status: int, code: str, message: str, **extra: Any) -> httpx.Response:
    return httpx.Response(status, json={"error": code, "message": message, **extra})


# -- schemas --------------------------------------------------------------------------------


def test_llm_parameters_are_self_contained_and_hide_the_idempotency_key() -> None:
    for tool in catalog():
        description, properties, required = llm_parameters(tool)
        dumped = json.dumps([properties, required])
        assert description
        assert "$ref" not in dumped and "x-phi" not in dumped
        assert "idempotency_key" not in dumped
    _, properties, required = llm_parameters("search_open_slots")
    assert required == ["date_from"]
    assert properties["date_from"]["format"] == "date"


# -- call_tool ------------------------------------------------------------------------------


def run(tool: str, args: dict[str, Any], gw: Gateway) -> dict[str, Any]:
    async def go() -> dict[str, Any]:
        client = gw.client()
        try:
            return await call_tool(client, tool, args)
        finally:
            await client.aclose()

    return asyncio.run(go())


def test_verify_sends_auth_call_id_and_the_contract_body() -> None:
    gw = Gateway(ok({"verified": True, "attempts_remaining": 2}))
    result = run(
        "verify_caller", {"full_name": "Jordan Testwell", "date_of_birth": "1980-01-02"}, gw
    )
    [req] = gw.requests
    assert req.url == "http://gateway.test/tools/verify_caller"
    assert req.headers["authorization"] == f"Bearer {'t' * 32}"
    assert req.headers["x-call-id"] == CALL
    assert gw.bodies() == [{"full_name": "Jordan Testwell", "date_of_birth": "1980-01-02"}]
    assert result == {"verified": True, "attempts_remaining": 2}


def test_booking_changes_get_a_fresh_idempotency_key_per_decision() -> None:
    gw = Gateway(ok({"appointment": APPT}))
    run("book_appointment", {"slot_id": SLOT}, gw)
    run("book_appointment", {"slot_id": SLOT}, gw)
    first, second = (b["idempotency_key"] for b in gw.bodies())
    assert first.startswith(f"{CALL}:book_appointment:") and first != second
    # The gateway recognises the second as the same change by what it did (D23).


def test_an_llm_supplied_key_is_overwritten() -> None:
    gw = Gateway(ok({"appointment": APPT}))
    run("book_appointment", {"slot_id": SLOT, "idempotency_key": "chosen-by-llm"}, gw)
    assert gw.bodies()[0]["idempotency_key"] != "chosen-by-llm"


def test_read_only_tools_get_no_key() -> None:
    gw = Gateway(ok({"slots": []}))
    run("search_open_slots", {"date_from": "2030-03-05"}, gw)
    assert "idempotency_key" not in gw.bodies()[0]


@pytest.mark.parametrize(
    "failure", [httpx.Response(503), httpx.Response(502), httpx.ConnectError("refused")]
)
def test_retry_resends_the_identical_body(failure: httpx.Response | Exception) -> None:
    gw = Gateway(failure, ok({"appointment": APPT}))
    assert run("book_appointment", {"slot_id": SLOT}, gw) == {"appointment": APPT}
    assert len(gw.requests) == 2
    assert gw.bodies()[0] == gw.bodies()[1]  # same idempotency key: can't book twice


def test_refusals_come_back_with_alternatives() -> None:
    alt = {
        "slot_id": str(uuid.uuid4()),
        "starts_at": "2030-03-05T11:00:00-05:00",
        "ends_at": "2030-03-05T11:30:00-05:00",
        "provider_name": "Dr. Adaeze Okafor",
        "visit_type": "in_person",
    }
    gw = Gateway(refused(409, "slot_unavailable", "That time was just taken.", alternatives=[alt]))
    assert run("book_appointment", {"slot_id": SLOT}, gw) == {
        "error": "slot_unavailable",
        "message": "That time was just taken.",
        "alternatives": [alt],
    }
    assert len(gw.requests) == 1  # a refusal is an answer, not something to retry


def test_gateway_down_says_dont_promise_anything() -> None:
    result = run("book_appointment", {"slot_id": SLOT}, Gateway(httpx.ConnectError("refused")))
    assert result["error"] == "unavailable"
    assert "don't promise" in result["message"]


def test_contract_violation_is_unavailable_not_caller_error() -> None:
    gw = Gateway(ok({"appointment": APPT, "surprise": True}))
    assert run("book_appointment", {"slot_id": SLOT}, gw)["error"] == "unavailable"


def test_bad_arguments_never_reach_the_gateway_and_values_never_reach_the_message() -> None:
    gw = Gateway(ok({}))
    args = {"full_name": "Jordan Testwell", "date_of_birth": "Jan 2nd 1980"}
    result = run("verify_caller", args, gw)
    assert gw.requests == []
    assert result["error"] == "invalid_request"
    assert "date_of_birth" in result["message"]
    assert "Jan 2nd" not in result["message"] and "Testwell" not in result["message"]


def test_logs_carry_the_outcome_but_never_arguments_or_results() -> None:
    lines: list[str] = []
    sink = logger.add(
        lambda m: lines.append(str(m.record["message"]) + json.dumps(m.record["extra"]))
    )
    try:
        gw = Gateway(ok({"verified": False, "attempts_remaining": 1}))
        run("verify_caller", {"full_name": "Jordan Testwell", "date_of_birth": "1980-01-02"}, gw)
    finally:
        logger.remove(sink)
    text = "\n".join(lines)
    assert "tool call" in text and "verify_caller" in text
    assert "Testwell" not in text and "1980-01-02" not in text


# -- LLM wiring -----------------------------------------------------------------------------


def _event(type_: str, **fields: Any) -> SimpleNamespace:
    return SimpleNamespace(type=type_, **fields)


def _usage() -> SimpleNamespace:
    return SimpleNamespace(
        input_tokens=10,
        output_tokens=5,
        cache_creation_input_tokens=None,
        cache_read_input_tokens=None,
        output_tokens_details=None,
    )


def _tool_use_stream(tool: str, args: dict[str, Any]) -> list[SimpleNamespace]:
    block = SimpleNamespace(type="tool_use", id="toolu_wired", name=tool, input={})
    return [
        _event("message_start", message=SimpleNamespace(usage=_usage())),
        _event("content_block_start", index=0, content_block=block),
        _event(
            "content_block_delta", index=0, delta=SimpleNamespace(partial_json=json.dumps(args))
        ),
        _event("content_block_stop", index=0),
        _event("message_delta", delta=SimpleNamespace(stop_reason="tool_use"), usage=_usage()),
        _event("message_stop"),
    ]


def _text_stream(text: str) -> list[SimpleNamespace]:
    return [
        _event("message_start", message=SimpleNamespace(usage=_usage())),
        _event("content_block_start", index=0, content_block=SimpleNamespace(type="text", text="")),
        _event("content_block_delta", index=0, delta=SimpleNamespace(text=text)),
        _event("content_block_stop", index=0),
        _event("message_delta", delta=SimpleNamespace(stop_reason="end_turn"), usage=_usage()),
        _event("message_stop"),
    ]


def test_real_anthropic_service_drives_the_flow_through_the_gateway() -> None:
    """The real AnthropicLLMService, with only the API mocked, inside a Flows graph: Claude calls
    verify_caller, our handler calls the gateway, Flows moves to the next node, and Claude's
    next request offers that node's tools and carries our tool result."""
    from pipecat.flows import FlowManager
    from pipecat.processors.aggregators.llm_response_universal import (
        LLMContextAggregatorPair as Pair,
    )

    from voice_runtime.flows import ConfigFlow

    _, llm, _ = build_services(
        on_anthropic(CLINIC), {"DEEPGRAM_API_KEY": "x", "ANTHROPIC_API_KEY": "y"}
    )
    gw = Gateway(ok({"verified": True, "attempts_remaining": 2}))
    args = {"full_name": "Jordan Testwell", "date_of_birth": "1980-01-02"}
    streams = [_tool_use_stream("verify_caller", args), _text_stream("Thanks, you're verified.")]
    sent: list[dict[str, Any]] = []

    async def create(**kwargs: Any) -> AsyncIterator[SimpleNamespace]:
        sent.append(kwargs)
        events = streams.pop(0) if streams else _text_stream("...")

        async def stream() -> AsyncIterator[SimpleNamespace]:
            for e in events:
                yield e

        return stream()

    llm._client.beta.messages.create = create  # type: ignore[method-assign]
    context = LLMContext(
        messages=[{"role": "user", "content": "It's Jordan Testwell, 1980-01-02."}]
    )
    pair = Pair(context)

    async def go() -> None:
        worker = PipelineWorker(
            Pipeline([pair.user(), llm, pair.assistant()]), idle_timeout_secs=None
        )
        runner = WorkerRunner(handle_sigint=False)
        await runner.add_workers(worker)
        task = asyncio.create_task(runner.run())
        await asyncio.sleep(0.05)
        flow = ConfigFlow(CLINIC, gw.client())
        fm = FlowManager(
            worker=worker,
            llm=llm,
            context_aggregator=pair,
            global_functions=list(flow.global_functions()),
        )
        flow.initial_state(fm)
        await fm.initialize(flow.node("verify", None))
        for _ in range(500):
            if len(sent) >= 2:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.1)
        await worker.cancel()
        await task

    asyncio.run(asyncio.wait_for(go(), 15))

    assert sorted(t["name"] for t in sent[0]["tools"]) == [
        "escalate_to_human", "search_knowledge", "verify_caller"
    ]  # fmt: skip
    assert gw.bodies() == [args]
    assert "find_patient_appointments" in {t["name"] for t in sent[1]["tools"]}
    results = [
        block
        for m in sent[1]["messages"]
        if isinstance(m["content"], list)
        for block in m["content"]
        if block.get("type") == "tool_result"
    ]
    assert [r["tool_use_id"] for r in results] == ["toolu_wired"]


def test_real_groq_service_drives_the_flow_through_the_gateway() -> None:
    """The same, on Groq (the default, D53), with only Groq's HTTP API mocked: gpt-oss calls
    verify_caller as an OpenAI-style tool call, Flows moves on, and the next request offers the
    next node's tools and carries our tool result. The tool restrictions are Flows', not the
    model's: each request lists only the current node's tools."""
    from pipecat.flows import FlowManager
    from pipecat.processors.aggregators.llm_response_universal import (
        LLMContextAggregatorPair as Pair,
    )

    from voice_runtime.flows import ConfigFlow

    args = {"full_name": "Jordan Testwell", "date_of_birth": "1980-01-02"}
    sent: list[dict[str, Any]] = []
    replies: list[Any] = [
        groq_tool_call("verify_caller", args),
        groq_text("Thanks, you're verified."),
    ]
    http = httpx2.AsyncClient(transport=groq_transport(replies, sent))
    _, llm, _ = build_services(
        without_fallback(CLINIC), {"DEEPGRAM_API_KEY": "x", "GROQ_API_KEY": "y"}, llm_http=http
    )
    gw = Gateway(ok({"verified": True, "attempts_remaining": 2}))
    context = LLMContext(
        messages=[{"role": "user", "content": "It's Jordan Testwell, 1980-01-02."}]
    )
    pair = Pair(context)

    async def go() -> None:
        worker = PipelineWorker(
            Pipeline([pair.user(), llm, pair.assistant()]), idle_timeout_secs=None
        )
        runner = WorkerRunner(handle_sigint=False)
        await runner.add_workers(worker)
        task = asyncio.create_task(runner.run())
        await asyncio.sleep(0.05)
        flow = ConfigFlow(CLINIC, gw.client())
        fm = FlowManager(
            worker=worker,
            llm=llm,
            context_aggregator=pair,
            global_functions=list(flow.global_functions()),
        )
        flow.initial_state(fm)
        await fm.initialize(flow.node("verify", None))
        for _ in range(500):
            if len(sent) >= 2:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.1)
        await worker.cancel()
        await task

    asyncio.run(asyncio.wait_for(go(), 15))

    def names(body: dict[str, Any]) -> list[str]:
        return sorted(t["function"]["name"] for t in body["tools"])

    assert names(sent[0]) == ["escalate_to_human", "search_knowledge", "verify_caller"]
    assert gw.bodies() == [args]
    assert "find_patient_appointments" in names(sent[1])
    assert "book_appointment" not in names(sent[1])  # not offered until its node
    results = [m for m in sent[1]["messages"] if m.get("role") == "tool"]
    assert [r["tool_call_id"] for r in results] == ["call_wired"]
    assert json.loads(results[0]["content"])["verified"] is True
