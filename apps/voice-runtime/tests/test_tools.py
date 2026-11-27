"""Gateway-backed tools with the gateway (httpx.MockTransport) and the LLM (Anthropic stream) mocked."""

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from loguru import logger
from pipecat.adapters.llm.schemas.tools_schema import ToolsSchema
from pipecat.frames.frames import FunctionCallResultProperties, LLMContextFrame
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import LLMContextAggregatorPair
from pipecat.workers.runner import WorkerRunner

from voice_runtime.config import load_deployment
from voice_runtime.gateway import GatewayClient, GatewaySettings, catalog
from voice_runtime.pipeline import build_services
from voice_runtime.tools import tools_for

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


class Params:
    """What Pipecat hands a function handler."""

    def __init__(self, name: str, args: dict[str, Any], tool_call_id: str = "toolu_01") -> None:
        self.function_name, self.arguments, self.tool_call_id = name, args, tool_call_id
        self.results: list[tuple[Any, FunctionCallResultProperties | None]] = []

    async def result_callback(
        self, result: Any, *, properties: FunctionCallResultProperties | None = None
    ) -> None:
        self.results.append((result, properties))


def run(
    tool: str,
    args: dict[str, Any],
    gw: Gateway,
    transfer: Any = None,
    tool_call_id: str = "toolu_01",
) -> Params:
    schema = next(s for s in tools_for(CLINIC, gw.client(), transfer) if s.name == tool)
    params = Params(tool, args, tool_call_id)
    assert schema.handler is not None
    asyncio.run(schema.handler(params))  # type: ignore[arg-type]
    return params


# -- schemas --------------------------------------------------------------------------------


def test_one_llm_tool_per_enabled_tool_in_contract_order() -> None:
    schemas = tools_for(CLINIC, Gateway(ok({})).client())
    assert [s.name for s in schemas] == list(catalog())
    assert set(CLINIC.tools.enabled) == set(catalog())


def test_llm_schemas_are_self_contained_and_hide_the_idempotency_key() -> None:
    for s in tools_for(CLINIC, Gateway(ok({})).client()):
        dumped = json.dumps(s.to_default_dict())
        assert "$ref" not in dumped and "x-phi" not in dumped
        assert "idempotency_key" not in dumped
        assert s.description
    book = next(
        s for s in tools_for(CLINIC, Gateway(ok({})).client()) if s.name == "book_appointment"
    )
    assert book.required == ["slot_id"]
    assert book.properties["slot_id"]["format"] == "uuid"


def test_no_gateway_no_tools_and_unknown_tools_rejected() -> None:
    assert tools_for(CLINIC, None) == []
    tools = CLINIC.tools.model_copy(update={"enabled": ["book_appointment", "teleport"]})
    with pytest.raises(ValueError, match="teleport"):
        tools_for(CLINIC.model_copy(update={"tools": tools}), Gateway(ok({})).client())


def test_only_enabled_tools() -> None:
    tools = CLINIC.tools.model_copy(update={"enabled": ["search_open_slots"]})
    d = CLINIC.model_copy(update={"tools": tools})
    assert [s.name for s in tools_for(d, Gateway(ok({})).client())] == ["search_open_slots"]


# -- handlers -------------------------------------------------------------------------------


def test_verify_sends_auth_call_id_and_the_contract_body() -> None:
    gw = Gateway(ok({"verified": True, "attempts_remaining": 2}))
    p = run("verify_caller", {"full_name": "Jordan Testwell", "date_of_birth": "1980-01-02"}, gw)
    [req] = gw.requests
    assert req.url == "http://gateway.test/tools/verify_caller"
    assert req.headers["authorization"] == f"Bearer {'t' * 32}"
    assert req.headers["x-call-id"] == CALL
    assert gw.bodies() == [{"full_name": "Jordan Testwell", "date_of_birth": "1980-01-02"}]
    assert p.results == [({"verified": True, "attempts_remaining": 2}, None)]


def test_booking_gets_an_idempotency_key_from_the_tool_call() -> None:
    gw = Gateway(ok({"appointment": APPT}))
    p = run("book_appointment", {"slot_id": SLOT}, gw, tool_call_id="toolu_01AbC")
    assert gw.bodies() == [{"slot_id": SLOT, "idempotency_key": f"{CALL}:toolu_01AbC"}]
    assert p.results[0][0] == {"appointment": APPT}


def test_an_llm_supplied_key_is_overwritten() -> None:
    gw = Gateway(ok({"appointment": APPT}))
    run("book_appointment", {"slot_id": SLOT, "idempotency_key": "chosen-by-llm"}, gw)
    assert gw.bodies()[0]["idempotency_key"] == f"{CALL}:toolu_01"


def test_read_only_tools_get_no_key() -> None:
    gw = Gateway(ok({"slots": []}))
    run("search_open_slots", {"date_from": "2030-03-05"}, gw)
    assert "idempotency_key" not in gw.bodies()[0]


@pytest.mark.parametrize(
    "failure", [httpx.Response(503), httpx.Response(502), httpx.ConnectError("refused")]
)
def test_retry_resends_the_identical_body(failure: httpx.Response | Exception) -> None:
    gw = Gateway(failure, ok({"appointment": APPT}))
    p = run("book_appointment", {"slot_id": SLOT}, gw)
    assert len(gw.requests) == 2
    assert gw.bodies()[0] == gw.bodies()[1]  # same idempotency key: can't book twice
    assert p.results[0][0] == {"appointment": APPT}


def test_refusals_reach_the_llm_with_alternatives() -> None:
    alt = {
        "slot_id": str(uuid.uuid4()),
        "starts_at": "2030-03-05T11:00:00-05:00",
        "ends_at": "2030-03-05T11:30:00-05:00",
        "provider_name": "Dr. Adaeze Okafor",
        "visit_type": "in_person",
    }
    gw = Gateway(refused(409, "slot_unavailable", "That time was just taken.", alternatives=[alt]))
    p = run("book_appointment", {"slot_id": SLOT}, gw)
    assert p.results[0][0] == {
        "error": "slot_unavailable",
        "message": "That time was just taken.",
        "alternatives": [alt],
    }
    assert len(gw.requests) == 1  # a refusal is an answer, not something to retry


def test_unverified_caller_refusal_is_passed_on() -> None:
    gw = Gateway(refused(403, "verification_required", "Verify first."))
    p = run("cancel_appointment", {"appointment_id": APPT["appointment_id"]}, gw)
    assert p.results[0][0]["error"] == "verification_required"


def test_gateway_down_tells_the_llm_not_to_promise_anything() -> None:
    gw = Gateway(httpx.ConnectError("refused"))
    p = run("book_appointment", {"slot_id": SLOT}, gw)
    assert p.results[0][0]["error"] == "unavailable"
    assert "don't promise" in p.results[0][0]["message"]
    assert len(gw.requests) == 2  # one retry


def test_contract_violation_is_unavailable_not_caller_error() -> None:
    gw = Gateway(ok({"appointment": APPT, "surprise": True}))
    p = run("book_appointment", {"slot_id": SLOT}, gw)
    assert p.results[0][0]["error"] == "unavailable"


def test_bad_arguments_never_reach_the_gateway_and_values_never_reach_the_message() -> None:
    gw = Gateway(ok({}))
    p = run("verify_caller", {"full_name": "Jordan Testwell", "date_of_birth": "Jan 2nd 1980"}, gw)
    assert gw.requests == []
    result = p.results[0][0]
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


def test_escalation_transfers_without_the_llm_talking_over_it() -> None:
    lines: list[str] = []

    async def transfer(line: str) -> None:
        lines.append(line)

    handoff = {
        "handoff_number": "+12025550143",
        "handoff_message": CLINIC.escalation.handoff_message,
    }
    p = run("escalate_to_human", {"reason": "caller_requested"}, Gateway(ok(handoff)), transfer)
    [(result, props)] = p.results
    assert result == {**handoff, "status": "transferring"}
    assert props is not None and props.run_llm is False
    assert lines == [CLINIC.escalation.handoff_message]


def test_escalation_without_a_phone_line_lets_the_llm_say_the_handoff() -> None:
    handoff = {"handoff_number": "+12025550143", "handoff_message": "Please hold."}
    p = run("escalate_to_human", {"reason": "cannot_help"}, Gateway(ok(handoff)))
    assert p.results == [(handoff, None)]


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


def test_llm_tool_call_runs_through_the_gateway_and_back() -> None:
    """The real AnthropicLLMService with only the API mocked: Claude asks to book, Pipecat runs
    our handler, the handler calls the gateway, and the result goes back to Claude."""
    clinic = CLINIC
    _, llm, _ = build_services(clinic, {"DEEPGRAM_API_KEY": "x", "ANTHROPIC_API_KEY": "y"})
    gw = Gateway(ok({"appointment": APPT}))
    streams = [
        _tool_use_stream("book_appointment", {"slot_id": SLOT}),
        _text_stream("You're booked."),
    ]
    sent: list[dict[str, Any]] = []

    async def create(**kwargs: Any) -> AsyncIterator[SimpleNamespace]:
        sent.append(kwargs)
        events = streams.pop(0)

        async def stream() -> AsyncIterator[SimpleNamespace]:
            for e in events:
                yield e

        return stream()

    llm._client.beta.messages.create = create  # type: ignore[method-assign]
    tools = tools_for(clinic, gw.client())
    context = LLMContext(
        messages=[{"role": "user", "content": "Book the 10 AM, please."}],
        tools=ToolsSchema(standard_tools=tools),
    )
    pair = LLMContextAggregatorPair(context)

    async def go() -> None:
        worker = PipelineWorker(Pipeline([llm, pair.assistant()]), idle_timeout_secs=None)
        runner = WorkerRunner(handle_sigint=False)
        await runner.add_workers(worker)
        task = asyncio.create_task(runner.run())
        await worker.queue_frame(LLMContextFrame(context))
        for _ in range(500):
            if len(sent) >= 2 and not streams:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.1)
        await worker.cancel()
        await task

    asyncio.run(asyncio.wait_for(go(), 15))

    assert [t["name"] for t in sent[0]["tools"]] == list(catalog())
    assert gw.bodies() == [{"slot_id": SLOT, "idempotency_key": f"{CALL}:toolu_wired"}]
    # Claude's second request carries our tool result for its tool_use id.
    results = [
        block
        for m in sent[1]["messages"]
        if isinstance(m["content"], list)
        for block in m["content"]
        if block.get("type") == "tool_result"
    ]
    assert [r["tool_use_id"] for r in results] == ["toolu_wired"]
    assert APPT["appointment_id"] in json.dumps(results[0]["content"])
