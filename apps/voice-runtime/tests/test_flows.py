"""The conversation graph, driven by a scripted fake LLM through the real pipeline and FlowManager.

The fake LLM decides per node from a script; the gateway is a stateful fake behind
httpx.MockTransport. Nothing touches a provider, the network or Twilio.
"""

import asyncio
import json
import uuid
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from fakes import FakeSTT, FakeTTS
from pipecat.flows import FlowManager
from pipecat.frames.frames import (
    Frame,
    FunctionCallFromLLM,
    LLMContextFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMMessagesAppendFrame,
    LLMTextFrame,
)
from pipecat.processors.aggregators.llm_response_universal import (
    LLMUserAggregator,
    UserTurnStoppedMessage,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.services.llm_service import LLMService
from pipecat.transports.base_transport import BaseTransport
from pipecat.workers.runner import WorkerRunner

from voice_runtime import flows as flows_module
from voice_runtime.compliance import opening
from voice_runtime.config import Deployment, load_deployment
from voice_runtime.flows import ConfigFlow, FlowGateError, flow_for
from voice_runtime.gateway import GatewayClient, GatewaySettings
from voice_runtime.pipeline import build_worker

CLINIC = load_deployment(Path(__file__).parents[3] / "deployments/clinic-demo/deployment.yaml")
TZ = ZoneInfo("America/New_York")
OPEN = datetime(2030, 3, 4, 10, 0, tzinfo=TZ)  # Monday 10 AM
CLOSED = datetime(2030, 3, 4, 20, 0, tzinfo=TZ)  # Monday 8 PM
JORDAN = {"full_name": "Jordan Testwell", "date_of_birth": "1980-01-02"}
BOOKING_TOOLS = {"book_appointment", "reschedule_appointment", "cancel_appointment"}


def _slot(hour: int) -> dict[str, Any]:
    return {
        "slot_id": str(uuid.uuid4()),
        "starts_at": f"2030-03-05T{hour:02d}:00:00-05:00",
        "ends_at": f"2030-03-05T{hour:02d}:30:00-05:00",
        "provider_name": "Dr. Adaeze Okafor",
        "visit_type": "in_person",
    }


SLOTS = [_slot(10), _slot(11), _slot(14)]
TICKET = {
    "ticket_number": "INC-004211",
    "category": "vpn",
    "priority": "normal",
    "status": "open",
    "created_at": "2030-03-04T15:00:00+00:00",
}
APPT = {
    **{k: v for k, v in SLOTS[2].items() if k != "slot_id"},
    "appointment_id": str(uuid.uuid4()),
}


class FakeGateway:
    """Answers like the tool gateway. Per-tool queues of responses override the defaults."""

    def __init__(self, **queues: list[tuple[int, dict[str, Any]] | Exception]) -> None:
        self.queues = {k: list(v) for k, v in queues.items()}
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        tool = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content)
        self.calls.append((tool, body))
        if self.queues.get(tool):
            r = self.queues[tool].pop(0)
            if isinstance(r, Exception):
                raise r
            return httpx.Response(r[0], json=r[1])
        defaults: dict[str, dict[str, Any]] = {
            "verify_caller": {"verified": True, "attempts_remaining": 2},
            "find_patient_appointments": {"appointments": [APPT]},
            "search_open_slots": {"slots": SLOTS},
            "book_appointment": {"appointment": {**APPT, "starts_at": SLOTS[0]["starts_at"]}},
            "reschedule_appointment": {"appointment": APPT, "cancelled_appointment_id": APPT["appointment_id"]},
            "cancel_appointment": {"cancelled_appointment_id": APPT["appointment_id"], "starts_at": APPT["starts_at"]},
            "escalate_to_human": {"handoff_number": "+12025550143", "handoff_message": CLINIC.escalation.handoff_message},
            "verify_employee": {"verified": True, "attempts_remaining": 3},
            "create_ticket": {"ticket": TICKET},
            "get_ticket_status": {"tickets": [TICKET]},
            "request_password_reset": {"request_id": str(uuid.uuid4()), "status": "pending", "delivery": "a text"},
        }  # fmt: skip
        return httpx.Response(200, json=defaults[tool])

    def tools_called(self) -> list[str]:
        return [t for t, _ in self.calls]


Action = tuple[Any, ...] | Callable[[FlowManager], tuple[Any, ...]]


class ScriptedLLM(LLMService):  # type: ignore[misc]
    """Per node, a queue of actions: ("say", text) or ("call", tool, args). Records, for every
    inference, the node and exactly which tools the LLM could see."""

    def __init__(self, script: dict[str, list[Action]]) -> None:
        super().__init__()
        self.script = {k: list(v) for k, v in script.items()}
        self.fm: FlowManager | None = None
        self.seen: list[tuple[str, frozenset[str]]] = []
        self.refused: list[str] = []

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if not isinstance(frame, LLMContextFrame):
            await self.push_frame(frame, direction)
            return
        tools = frame.context.tools
        names = frozenset(t.name for t in getattr(tools, "standard_tools", []) or [])
        node = (self.fm.current_node if self.fm else None) or "?"
        self.seen.append((node, names))
        queue = self.script.get(node) or []
        action = queue.pop(0) if queue else ("say", "...")
        if callable(action):
            assert self.fm
            action = action(self.fm)
        await self.push_frame(LLMFullResponseStartFrame())
        if action[0] == "say":
            await self.push_frame(LLMTextFrame(action[1]))
        else:
            _, name, args = action
            if name not in names:
                self.refused.append(name)  # Pipecat answers "not available" to the LLM
            call = FunctionCallFromLLM(
                function_name=name, tool_call_id=f"toolu_{uuid.uuid4().hex[:8]}",
                arguments=args, context=frame.context,
            )  # fmt: skip
            await self.run_function_calls([call])
        await self.push_frame(LLMFullResponseEndFrame())


class Passthrough(FrameProcessor):
    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        await self.push_frame(frame, direction)


class FakeTransport(BaseTransport):
    def __init__(self) -> None:
        super().__init__()
        self._in, self._out = Passthrough(), Passthrough()
        self._register_event_handler("on_client_connected")
        self._register_event_handler("on_client_disconnected")

    def input(self) -> FrameProcessor:
        return self._in

    def output(self) -> FrameProcessor:
        return self._out


class Call:
    """One scripted call. Run with `caller` lines; inspect what happened."""

    def __init__(
        self,
        script: dict[str, list[Action]],
        gateway: FakeGateway | None = None,
        *,
        now: datetime = OPEN,
        d: Deployment = CLINIC,
        warm: bool = True,
        cold: bool = True,
        warm_fails: bool = False,
        caller_number: str | None = None,
        llm: "ScriptedLLM | None" = None,
        wrap_llm: Callable[[FrameProcessor], FrameProcessor] | None = None,
    ) -> None:
        self.llm = llm or ScriptedLLM(script)
        self.gateway = gateway or FakeGateway()
        self.tts = FakeTTS()
        self.briefings: list[str] = []
        self.cold_lines: list[str] = []
        client = GatewayClient(
            GatewaySettings("http://gateway.test", "t" * 32),
            str(uuid.uuid4()),
            http=httpx.AsyncClient(transport=httpx.MockTransport(self.gateway)),
        )

        async def warm_transfer(briefing: str) -> None:
            self.briefings.append(briefing)
            if warm_fails:
                raise RuntimeError("twilio said no")

        async def cold_transfer(line: str) -> None:
            self.cold_lines.append(line)

        self.flow = flow_for(
            d, client,
            warm_transfer=warm_transfer if warm else None,
            transfer=cold_transfer if cold else None,
            now=lambda: now,
        )  # fmt: skip
        self.transport = FakeTransport()
        seat = wrap_llm(self.llm) if wrap_llm else self.llm  # e.g. behind a fallback switcher
        services = lambda _d, _env: (FakeSTT(), seat, self.tts)  # noqa: E731
        self.worker = build_worker(
            self.transport, d, {}, services=services, flow=self.flow, caller_number=caller_number
        )
        self.fm: FlowManager | None = None
        self.events: list[tuple[str, str, str, str | None]] = []
        self.flow.on_event = lambda *e: self.events.append(e)

    def run(self, *caller: str, settle: float = 0.3) -> "Call":
        async def go() -> None:
            runner = WorkerRunner(handle_sigint=False)
            await runner.add_workers(self.worker)
            task = asyncio.create_task(runner.run())
            await asyncio.sleep(0.05)
            try:
                await self.transport._call_event_handler("on_client_connected", None)
                self.fm = self.flow_manager()
                self.llm.fm = self.fm
                for line in caller:
                    await self.quiet(settle)
                    if line.startswith(
                        "!turn "
                    ):  # a finished caller turn, as the aggregator reports it
                        await self.user_aggregator()._call_event_handler(
                            "on_user_turn_stopped", None,
                            UserTurnStoppedMessage(content=line[6:], timestamp=""),
                        )  # fmt: skip
                    elif line.startswith("!then_said "):
                        # Live order (D77): the read-back the runtime spoke is committed to the
                        # context after the caller's reply to it.
                        msgs = [{"role": "user", "content": line[11:]},
                                {"role": "assistant", "content": self.tts.said[-1]}]  # fmt: skip
                        await self.worker.queue_frame(LLMMessagesAppendFrame(msgs, run_llm=True))
                    else:
                        msg = {"role": "user", "content": line}
                        await self.worker.queue_frame(LLMMessagesAppendFrame([msg], run_llm=True))
                await self.quiet(settle)
                await asyncio.sleep(settle * 2)
            finally:  # a failing step must not leave the pipeline running (asyncio.run would hang)
                if not task.done():
                    await self.worker.cancel()
                await task

        asyncio.run(asyncio.wait_for(go(), 20))
        return self

    async def quiet(self, settle: float, longest: float = 8.0) -> None:
        """Until the call has been quiet for `settle` (no new LLM run, speech or gateway call):
        a fixed pause raced a slow CI runner when one line set off a long cascade of nodes."""
        waited = 0.0
        while True:
            before = (len(self.llm.seen), len(self.tts.said), len(self.gateway.calls))
            await asyncio.sleep(settle)
            waited += settle
            now = (len(self.llm.seen), len(self.tts.said), len(self.gateway.calls))
            if now == before or waited >= longest:
                return

    def flow_manager(self) -> FlowManager:
        for cell in (
            self.transport._event_handlers["on_client_connected"].handlers[0].__closure__ or []
        ):
            if isinstance(cell.cell_contents, FlowManager):
                return cell.cell_contents
        raise AssertionError("no FlowManager wired")

    def user_aggregator(self) -> LLMUserAggregator:
        stack: list[Any] = list(self.worker.pipeline.processors)
        while stack:  # the worker wraps our Pipeline in its own, so search nested ones
            p = stack.pop()
            if isinstance(p, LLMUserAggregator):
                return p
            stack.extend(getattr(p, "processors", []))
        raise AssertionError("no user aggregator")

    def nodes(self) -> list[str]:
        out: list[str] = []
        for node, _ in self.llm.seen:
            if not out or out[-1] != node:
                out.append(node)
        return out

    def tools_at(self, node: str) -> frozenset[str]:
        return next(tools for n, tools in self.llm.seen if n == node)


def first_offered(fm: FlowManager) -> tuple[Any, ...]:
    return ("call", "choose_slot", {"slot_id": next(iter(fm.state["offers"]["slots"]))})


# A yes that says more than yes, so the runtime leaves it to the LLM (D67, D77): the scripted
# LLM makes the call. Still a clear yes, so the confirm tool may run.
LONG_YES = "Yes, that's right, it's for my yearly checkup with the doctor."

HAPPY_BOOKING: dict[str, list[Action]] = {
    "greet": [("call", "start_verification", {})],
    "verify": [("call", "verify_caller", JORDAN)],
    "request": [("call", "book", {})],
    "offer_slots": [("call", "search_open_slots", {"date_from": "2030-03-05"}), first_offered],
    # The runtime reads the slot back (readback) and waits; the caller's yes lets it book.
    "confirm_booking": [("call", "book_appointment", {})],
    "wrap_up": [("call", "end_call", {})],
}


# -- the happy path ----------------------------------------------------------------------------


def test_booking_walks_the_graph_in_order() -> None:
    call = Call(HAPPY_BOOKING).run("I'd like to book a check-up.", LONG_YES)
    assert call.nodes() == [
        "greet", "verify", "request", "offer_slots", "confirm_booking", "wrap_up"
    ]  # fmt: skip
    assert call.gateway.tools_called() == ["verify_caller", "search_open_slots", "book_appointment"]
    # The booking used the slot the gateway offered and the code chose, not an LLM-made id.
    assert call.gateway.calls[-1][1]["slot_id"] == SLOTS[0]["slot_id"]
    assert call.tts.said[0] == opening(CLINIC)  # greeting spoken by the greet node
    assert "Thanks for calling. Goodbye!" in call.tts.said  # end node


def test_each_node_exposes_only_its_tools() -> None:
    call = Call(HAPPY_BOOKING).run("Book me in.", LONG_YES)
    g = {"escalate_to_human", "search_knowledge"}  # global: reachable from any node
    assert call.tools_at("greet") == g | {"start_verification"}
    assert call.tools_at("verify") == g | {"verify_caller"}
    assert call.tools_at("request") == g | {
        "find_patient_appointments", "book", "reschedule", "cancel"
    }  # fmt: skip
    assert call.tools_at("offer_slots") == g | {"search_open_slots", "choose_slot"}
    assert call.tools_at("confirm_booking") == g | {
        "book_appointment", "choose_other_slot", "pick_other_time", "change_request"
    }  # fmt: skip
    assert call.tools_at("wrap_up") == g | {"another_request", "end_call"}


def test_cancel_goes_from_request_straight_to_confirm() -> None:
    script: dict[str, list[Action]] = {
        **HAPPY_BOOKING,
        "request": [
            ("call", "find_patient_appointments", {}),
            ("call", "cancel", {"appointment_id": APPT["appointment_id"]}),
        ],
        "confirm_cancel": [("call", "cancel_appointment", {})],
    }
    call = Call(script).run("Cancel my appointment.", LONG_YES)
    assert call.nodes() == ["greet", "verify", "request", "confirm_cancel", "wrap_up"]
    assert call.tools_at("confirm_cancel") >= {"cancel_appointment"}
    assert not call.tools_at("confirm_cancel") & {"book_appointment", "reschedule_appointment"}
    assert call.gateway.calls[-1] == ("cancel_appointment", {
        "appointment_id": APPT["appointment_id"],
        "idempotency_key": call.gateway.calls[-1][1]["idempotency_key"],
    })  # fmt: skip


def test_reschedule_fills_both_ids_from_what_the_caller_chose() -> None:
    script: dict[str, list[Action]] = {
        **HAPPY_BOOKING,
        "request": [
            ("call", "find_patient_appointments", {}),
            ("call", "reschedule", {"appointment_id": APPT["appointment_id"]}),
        ],
        "offer_new_time": [("call", "search_open_slots", {"date_from": "2030-03-05"}), first_offered],
        "confirm_reschedule": [("call", "reschedule_appointment", {})],
    }  # fmt: skip
    call = Call(script).run("Move my appointment.", LONG_YES)
    assert call.nodes() == [
        "greet", "verify", "request", "offer_new_time", "confirm_reschedule", "wrap_up"
    ]  # fmt: skip
    tool, body = call.gateway.calls[-1]
    assert tool == "reschedule_appointment"
    assert body["appointment_id"] == APPT["appointment_id"]
    assert body["new_slot_id"] == SLOTS[0]["slot_id"]


def test_record_changing_tools_take_no_ids_from_the_llm() -> None:
    """`fill` hides the id fields from the LLM's tool schema; the code supplies them."""
    flow = ConfigFlow(CLINIC, GatewayClient(GatewaySettings("http://x", "t" * 32), "c"))
    fm = SimpleNamespace(
        state={"verified": True, "picked": {}, "request_label": None,
               "chosen": {"slots": SLOTS[0], "appointments": APPT}},
        get_current_context=lambda: [],
    )  # fmt: skip
    params = {
        f.name: set(f.properties)
        for node in ("confirm_booking", "confirm_reschedule", "confirm_cancel")
        for f in flow.node(node, fm)["functions"]  # type: ignore[arg-type, union-attr]
    }
    assert params["book_appointment"] == {"reason"}
    assert params["reschedule_appointment"] == set()
    assert params["cancel_appointment"] == set()


def test_choosing_again_forgets_the_earlier_pick() -> None:
    """Back in offer_slots (pick_other_time), the earlier slot can't be booked by accident."""
    script: dict[str, list[Action]] = {
        **HAPPY_BOOKING,
        "offer_slots": [
            ("call", "search_open_slots", {"date_from": "2030-03-05"}),
            first_offered,
            ("say", "Which other time works?"),
        ],
        "confirm_booking": [("call", "pick_other_time", {})],
    }
    call = Call(script).run("Book.", "Another time.", "Hmm.")
    assert call.nodes()[-1] == "offer_slots"
    assert call.fm is not None and "slot_id" not in call.fm.state["picked"]
    assert "book_appointment" not in call.gateway.tools_called()


# -- the verification gate ---------------------------------------------------------------------


def test_booking_tools_are_unreachable_before_verification() -> None:
    # An LLM that tries to book from greet and from verify, before verifying.
    script: dict[str, list[Action]] = {
        "greet": [("call", "book_appointment", {}), ("call", "start_verification", {})],
        "verify": [("call", "book_appointment", {}), ("call", "cancel_appointment", {})],
    }
    gw = FakeGateway(verify_caller=[(200, {"verified": False, "attempts_remaining": 1})])
    call = Call(script, gw).run("Book me.", "Try again.", "And again.")
    for node, tools in call.llm.seen:
        if node in ("greet", "verify"):
            assert not tools & BOOKING_TOOLS, node
    assert call.llm.refused == ["book_appointment", "book_appointment", "cancel_appointment"]
    assert not set(call.gateway.tools_called()) & BOOKING_TOOLS
    assert "request" not in call.nodes()


def test_failed_verification_stays_and_retries_then_succeeds() -> None:
    gw = FakeGateway(verify_caller=[(200, {"verified": False, "attempts_remaining": 1})])
    script = {
        **HAPPY_BOOKING,
        "verify": [("call", "verify_caller", JORDAN), ("call", "verify_caller", JORDAN)],
    }
    call = Call(script, gw).run("Book me.", "Let me spell it again.", "Yes.")
    assert call.gateway.tools_called()[:2] == ["verify_caller", "verify_caller"]
    assert call.nodes()[:3] == ["greet", "verify", "request"]


def test_locked_verification_escalates_to_a_warm_transfer() -> None:
    gw = FakeGateway(verify_caller=[(200, {"verified": False, "attempts_remaining": 0})])
    call = Call({**HAPPY_BOOKING}, gw).run("Book me.")
    assert call.nodes()[-1] == "verify"  # transfer node runs no inference
    assert call.gateway.tools_called() == ["verify_caller", "escalate_to_human"]
    assert call.gateway.calls[-1][1]["reason"] == "verification_failed"
    assert len(call.briefings) == 1 and "could not be verified" in call.briefings[0]


def test_booking_nodes_cannot_even_be_built_unverified() -> None:
    flow = ConfigFlow(CLINIC, GatewayClient(GatewaySettings("http://x", "t" * 32), "c"))

    unverified = SimpleNamespace(state={"verified": False, "picked": {}})
    gated = [name for name, node in CLINIC.flow.nodes.items() if node.requires_verified]
    assert {"request", "offer_slots", "confirm_booking", "confirm_cancel", "wrap_up"} <= set(gated)
    for name in gated:
        with pytest.raises(FlowGateError):
            flow.node(name, unverified)  # type: ignore[arg-type]


def _handler(node: str, tool: str) -> tuple[Any, list[str]]:
    """A ConfigFlow tool handler wired to a gateway that records what reaches it."""
    reached: list[str] = []

    def gateway(request: httpx.Request) -> httpx.Response:
        reached.append(request.url.path)
        return httpx.Response(200, json={"status": "booked"})

    client = GatewayClient(GatewaySettings("http://gateway.test", "t" * 32), "c",
                           http=httpx.AsyncClient(transport=httpx.MockTransport(gateway)))  # fmt: skip
    return ConfigFlow(CLINIC, client)._tool(node, tool).handler, reached


def test_a_write_handler_refuses_an_unverified_caller_on_its_own() -> None:
    # Defence in depth: even if a gated tool reached the LLM before verification (a graph
    # bug), its handler refuses and the gateway never sees the call.
    handle, reached = _handler("confirm_booking", "book_appointment")
    fm = SimpleNamespace(state={"verified": False, "picked": {"slot_id": "s1"}})
    result, node = asyncio.run(handle({}, fm))
    assert "Verify the caller first" in json.dumps(result) and node is None
    assert reached == []


def test_a_write_handler_needs_the_caller_to_have_chosen_first() -> None:
    handle, reached = _handler("confirm_booking", "book_appointment")
    fm = SimpleNamespace(
        state={"verified": True, "picked": {},
               "readback": {"node": "confirm_booking", "replies_before": 0}},
        get_current_context=lambda: [{"role": "user", "content": "Yes."}],
    )  # fmt: skip
    result, node = asyncio.run(handle({}, fm))
    assert "Nothing has been chosen for slot_id" in json.dumps(result) and node is None
    assert reached == []


def test_locked_verification_without_the_transfer_trigger_ends_without_a_transfer() -> None:
    triggers = CLINIC.escalation.triggers.model_copy(update={"verification_failed": False})
    escalation = CLINIC.escalation.model_copy(update={"triggers": triggers})
    d = CLINIC.model_copy(update={"escalation": escalation})
    gw = FakeGateway(verify_caller=[(200, {"verified": False, "attempts_remaining": 0})])
    call = Call({**HAPPY_BOOKING}, gw, d=d).run("Book me.")
    assert call.gateway.tools_called() == ["verify_caller"]  # no escalate_to_human
    assert call.briefings == [] and call.cold_lines == []
    assert "request" not in call.nodes()


def test_llm_cannot_book_a_slot_it_was_not_offered_or_touch_unlisted_appointments() -> None:
    script: dict[str, list[Action]] = {
        **HAPPY_BOOKING,
        "request": [
            ("call", "cancel", {"appointment_id": str(uuid.uuid4())}),  # never listed
            ("call", "book", {}),
        ],
        "offer_slots": [
            ("call", "choose_slot", {"slot_id": str(uuid.uuid4())}),  # invented
            ("call", "search_open_slots", {"date_from": "2030-03-05"}),
            first_offered,
        ],
    }
    call = Call(script).run("Book.", "OK.", "Fine.", "Yes.")
    assert "cancel_appointment" not in call.gateway.tools_called()
    assert call.gateway.calls[-1][0] == "book_appointment"
    assert call.gateway.calls[-1][1]["slot_id"] == SLOTS[0]["slot_id"]


# -- retries and refusals ----------------------------------------------------------------------


def test_slot_taken_goes_back_to_offering_the_alternatives() -> None:
    alt = _slot(15)
    gw = FakeGateway(
        book_appointment=[
            (409, {"error": "slot_unavailable", "message": "Taken.", "alternatives": [alt]})
        ]
    )
    script = {
        **HAPPY_BOOKING,
        "offer_slots": [
            ("call", "search_open_slots", {"date_from": "2030-03-05"}),
            first_offered,
            first_offered,
        ],
        "confirm_booking": [("call", "book_appointment", {}), ("call", "book_appointment", {})],
    }
    call = Call(script, gw).run("Book.", LONG_YES, LONG_YES)
    assert call.nodes() == [
        "greet",
        "verify",
        "request",
        "offer_slots",
        "confirm_booking",
        "offer_slots",
        "confirm_booking",
        "wrap_up",
    ]
    booked = [b for t, b in call.gateway.calls if t == "book_appointment"]
    assert [b["slot_id"] for b in booked] == [SLOTS[0]["slot_id"], alt["slot_id"]]


def test_gateway_down_stays_put_and_a_retry_books_once() -> None:
    gw = FakeGateway(book_appointment=[httpx.ConnectError("down"), httpx.ConnectError("down")])
    script = {
        **HAPPY_BOOKING,
        "confirm_booking": [("call", "book_appointment", {}), ("call", "book_appointment", {})],
    }
    call = Call(script, gw).run("Book.", "Yes.", "Please try again.")
    booked = [b for t, b in call.gateway.calls if t == "book_appointment"]
    # Client retry (same key) twice failed; the LLM's retry is a new decision with a new key.
    assert len(booked) == 3
    assert (
        booked[0]["idempotency_key"] == booked[1]["idempotency_key"] != booked[2]["idempotency_key"]
    )
    assert call.nodes()[-2:] == ["confirm_booking", "wrap_up"]


# -- escalation from anywhere ------------------------------------------------------------------


@pytest.mark.parametrize("node", ["greet", "verify", "request", "offer_slots", "confirm_booking"])
def test_llm_can_escalate_an_emergency_from_any_node(node: str) -> None:
    script = {k: list(v) for k, v in HAPPY_BOOKING.items()}
    script[node] = [
        (
            "call",
            "escalate_to_human",
            {"reason": "emergency", "summary": "Caller has chest pain"},
        )
    ]
    call = Call(script).run("Book.", LONG_YES)
    after = call.nodes()[call.nodes().index(node) + 1 :]
    assert after in ([], ["transfer"])  # on a real call our stream closes as the transfer starts
    if after:
        # Only the global functions (escalation no-ops now); the node never runs inference itself.
        assert call.tools_at("transfer") == {"escalate_to_human", "search_knowledge"}
    assert call.gateway.calls[-1][0] == "escalate_to_human"
    [briefing] = call.briefings
    assert "reported an emergency" in briefing
    assert "Caller has chest pain" in briefing


def test_keyword_escalates_in_code_even_if_the_llm_does_not() -> None:
    script: dict[str, list[Action]] = {"greet": [("say", "Sure, what's going on?")] * 3}
    call = Call(script).run("Hi.", "!turn I have chest pain and I can't breathe")
    assert call.gateway.tools_called() == ["escalate_to_human"]
    assert call.gateway.calls[0][1] == {"reason": "emergency"}
    assert len(call.briefings) == 1


EMERGENCY_LINE = CLINIC.escalation.emergency_line or ""


def test_the_emergency_line_comes_first_and_the_turn_gets_no_llm_run() -> None:
    """D75: mid-verification, "chest pain" is answered by the runtime's 911 line before any
    verification, booking or transfer logic, and the LLM never runs on that turn."""
    script: dict[str, list[Action]] = {
        **HAPPY_BOOKING,
        "verify": [("say", "Could you spell your last name?")] * 3,
    }
    call = Call(script).run("Book me in.", "Wait, I have chest pain right now.")
    after = call.tts.said[call.tts.said.index(EMERGENCY_LINE) :]
    assert after[0] == EMERGENCY_LINE
    assert "Could you spell your last name?" not in call.tts.said
    assert call.gateway.tools_called()[-1] == "escalate_to_human"
    assert len(call.briefings) == 1


def test_the_emergency_line_is_said_even_after_a_transfer_started() -> None:
    """Call 2 of 2026-12-09: the caller asked for a person, the transfer began, then said
    "Chest pain right now." The keyword was ignored because the call was already escalated."""
    script = {"greet": [("call", "escalate_to_human", {"reason": "caller_requested"})]}
    call = Call(script).run("Just get me a person.", "Chest pain right now.")
    assert call.tts.said.count(EMERGENCY_LINE) == 1
    assert len(call.briefings) == 1  # still one transfer


def test_the_emergency_line_is_said_once() -> None:
    script: dict[str, list[Action]] = {"greet": [("say", "Okay.")] * 3}
    call = Call(script).run("I have chest pain.", "!turn I can\u2019t breathe")
    assert call.tts.said.count(EMERGENCY_LINE) == 1


@pytest.mark.parametrize(
    "said", ["I CAN\u2019T BREATHE", "chest pain", "I think it's a heart attack"]
)
def test_is_emergency_reads_keywords_whatever_the_case_or_apostrophe(said: str) -> None:
    flow = ConfigFlow(CLINIC, GatewayClient(GatewaySettings("http://x", "t" * 32), "c"))
    assert flow.is_emergency(said)
    assert not flow.is_emergency("my chest is fine, just a checkup")


def test_call_4_the_flow_records_the_transfer_the_transcript_cannot_show() -> None:
    """D76: the warm transfer leaves no transcript line, so the call's events carry it."""
    script = {"greet": [("call", "escalate_to_human", {"reason": "caller_requested"})]}
    call = Call(script).run("Can I just talk to a person?")
    assert call.events == [
        ("tool", "escalate_to_human", "ok", None),
        ("transfer", "warm", "started", "caller_requested"),
    ]


def test_a_failed_transfer_and_tool_errors_are_call_events() -> None:
    script = {"greet": [("call", "escalate_to_human", {"reason": "caller_requested"})]}
    call = Call(script, warm_fails=True).run("A person, please.")
    assert call.events[-2:] == [
        ("transfer", "warm", "started", "caller_requested"),
        ("transfer", "warm", "failed", None),
    ]
    after = Call(script, now=CLOSED).run("A person, please.")
    assert after.events[-1] == ("transfer", "after_hours", "not_started", "caller_requested")


def test_escalation_after_hours_goes_to_the_after_hours_path() -> None:
    script = {
        **HAPPY_BOOKING,
        "greet": [("call", "escalate_to_human", {"reason": "caller_requested"})],
    }
    call = Call(script, now=CLOSED).run("Can I talk to a person?")
    assert call.nodes() == ["greet", "after_hours"]
    assert call.briefings == [] and call.cold_lines == []


def test_emergency_after_hours_says_911() -> None:
    script = {"greet": [("call", "escalate_to_human", {"reason": "emergency"})]}
    flow_nodes: list[Any] = []
    call = Call(script, now=CLOSED)
    original = call.flow.after_hours
    call.flow.after_hours = lambda emergency: (
        flow_nodes.append(original(emergency)) or flow_nodes[-1]
    )  # type: ignore[method-assign]
    call.run("Help, chest pain!")
    assert "call 911" in flow_nodes[0]["task_messages"][0]["content"]


def test_without_any_transfer_the_caller_gets_the_front_desk_message() -> None:
    script = {"greet": [("call", "escalate_to_human", {"reason": "caller_requested"})]}
    call = Call(script, warm=False, cold=False).run("A person, please.")
    assert call.nodes() == ["greet", "no_transfer"]


def test_cold_transfer_when_no_warm_transfer_is_available() -> None:
    script = {"greet": [("call", "escalate_to_human", {"reason": "caller_requested"})]}
    call = Call(script, warm=False).run("A person, please.")
    assert call.cold_lines == [CLINIC.escalation.handoff_message]


def test_a_failed_warm_transfer_tells_the_caller_instead_of_dead_air() -> None:
    script = {"greet": [("call", "escalate_to_human", {"reason": "caller_requested"})]}
    call = Call(script, warm_fails=True).run("A person, please.")
    assert len(call.briefings) == 1
    assert call.nodes() == ["greet", "no_transfer"]


def test_escalating_twice_transfers_once() -> None:
    script = {"greet": [("call", "escalate_to_human", {"reason": "other"})]}
    call = Call(script).run("Person.", "!turn chest pain")
    assert call.gateway.tools_called() == ["escalate_to_human"]
    assert len(call.briefings) == 1


def test_briefing_is_built_from_state_and_redacted() -> None:
    flow = ConfigFlow(CLINIC, GatewayClient(GatewaySettings("http://x", "t" * 32), "c"))
    fm = SimpleNamespace(
        state={"verified": True, "request_label": "reschedule an appointment", "escalated": True}
    )
    asyncio.run(flow.on_caller_turn(fm, "Hi, my name is Jordan Testwell."))  # type: ignore[arg-type]

    text = flow.briefing(
        fm,  # type: ignore[arg-type]
        "caller_requested",
        "Jordan Testwell, born March 5th 1990, call back on 202-555-0177 about Thursday",
    )
    assert text.startswith("Hi, this is Ava, the virtual assistant.")
    assert "They have been verified." in text and "They want to reschedule an appointment." in text
    for leak in ("Testwell", "1990", "555-0177"):
        assert leak not in text
    assert "a phone number" in text and "Thursday" in text
    assert flows_module.SPOKEN_PLACEHOLDERS["[NAME]"] == "the caller"


def test_briefing_learns_the_name_from_verification_even_without_a_cue() -> None:
    script: dict[str, list[Action]] = {
        **HAPPY_BOOKING,
        "request": [
            ("call", "escalate_to_human", {"reason": "cannot_help", "summary": "Jordan Testwell wants a refill"})
        ],
    }  # fmt: skip
    call = Call(script).run("Book.")
    [briefing] = call.briefings
    assert "Testwell" not in briefing and "Jordan" not in briefing
    assert "They have been verified." in briefing
    assert "the caller wants a refill" in briefing


def test_briefing_limit_an_unintroduced_name_can_get_through() -> None:
    # Documented limit (D18, D24): never said with a cue, never verified.
    flow = ConfigFlow(CLINIC, GatewayClient(GatewaySettings("http://x", "t" * 32), "c"))
    fm = SimpleNamespace(state={"verified": False})
    text = flow.briefing(fm, "emergency", "Jordan Testwell has chest pain")  # type: ignore[arg-type]
    assert "Jordan Testwell" in text


def test_keyword_hook_never_waits_on_the_pipeline() -> None:
    """Regression: the hook runs inside the user aggregator. Waiting there for a node change
    (whose frames must pass that same aggregator) deadlocked the call."""
    gw = FakeGateway()
    client = GatewayClient(
        GatewaySettings("http://gateway.test", "t" * 32),
        str(uuid.uuid4()),
        http=httpx.AsyncClient(transport=httpx.MockTransport(gw)),
    )
    briefings: list[str] = []

    async def warm(b: str) -> None:
        briefings.append(b)

    flow = ConfigFlow(CLINIC, client, warm_transfer=warm, now=lambda: OPEN)
    stuck = asyncio.Event()

    async def never_finishes(_node: Any) -> None:
        await stuck.wait()  # a pipeline that can't move

    queued: list[Any] = []

    async def queue_frame(frame: Any) -> None:
        queued.append(frame)  # a pipeline task's queue_frame only queues

    fm = SimpleNamespace(
        state={"verified": False}, current_node="greet", set_node_from_config=never_finishes,
        worker=SimpleNamespace(queue_frame=queue_frame),
    )  # fmt: skip

    async def go() -> None:
        await asyncio.wait_for(flow.on_caller_turn(fm, "I have chest pain"), 0.5)  # type: ignore[arg-type]
        await asyncio.sleep(0.3)  # the escalation carries on in the background

    asyncio.run(go())
    assert [f.text for f in queued] == [CLINIC.escalation.emergency_line]  # said first (D75)
    assert gw.tools_called() == ["escalate_to_human"]
    assert len(briefings) == 1


# -- the booking path in code (found live, 2026-12-08) ---------------------------------------

READBACK = (
    "Just to confirm: Tuesday, March 5th at 10:00 AM with Dr. Adaeze Okafor. Shall I book that?"
)


def test_the_read_back_is_said_from_the_chosen_slot_not_by_the_model() -> None:
    call = Call(HAPPY_BOOKING).run("I'd like to book a check-up.", "Yes, that's right.")
    # The slot's own date, time and provider, from the gateway's data; the LLM said nothing.
    assert READBACK in call.tts.said
    assert call.gateway.tools_called()[-1] == "book_appointment"


def test_booking_waits_for_a_clear_yes_to_the_read_back() -> None:
    book, ask = ("call", "book_appointment", {}), ("say", "Shall I book it?")
    # A refused call goes back to the LLM at once, so it asks again before the next try.
    script = {**HAPPY_BOOKING, "confirm_booking": [book, ask, book, ask, book]}
    call = Call(script).run("Book me in.", "Hmm, let me think.", "No, wait.", "Yes, please.")
    # The first two tries were refused in code; only the third, after "yes", reached the gateway.
    assert call.gateway.tools_called().count("book_appointment") == 1
    assert call.nodes()[-1] == "wrap_up"


def test_without_a_yes_nothing_is_booked() -> None:
    book, ask = ("call", "book_appointment", {}), ("say", "Shall I book it?")
    script = {**HAPPY_BOOKING, "confirm_booking": [book, ask]}
    call = Call(script).run("Book me in.", "No, that's not right.")
    assert "book_appointment" not in call.gateway.tools_called()
    assert call.nodes()[-1] == "confirm_booking"


def _confirm_fm(replies: list[str], readback: dict[str, Any] | None) -> SimpleNamespace:
    return SimpleNamespace(
        state={"verified": True, "picked": {"slot_id": SLOTS[0]["slot_id"]}, "readback": readback},
        get_current_context=lambda: [{"role": "user", "content": r} for r in replies],
    )  # fmt: skip


@pytest.mark.parametrize(
    ("replies", "readback", "refusal"),
    [
        (["Yes."], None, "Nothing has been read back"),  # no read-back said
        (["Yes."], {"node": "confirm_reschedule", "replies_before": 0}, "Nothing has been read"),
        (["Book me in, yes."], {"node": "confirm_booking", "replies_before": 1}, "Wait for"),
        (["Okay.", "Actually, no."], {"node": "confirm_booking", "replies_before": 1}, "clearly"),
    ],
)  # fmt: skip
def test_a_confirm_tool_is_refused_in_code_before_the_gateway(
    replies: list[str], readback: dict[str, Any] | None, refusal: str
) -> None:
    # A "yes" from before the read-back doesn't count, nor one to another node's read-back.
    handle, reached = _handler("confirm_booking", "book_appointment")
    result, node = asyncio.run(handle({}, _confirm_fm(replies, readback)))
    assert refusal in json.dumps(result) and node is None
    assert reached == []


def test_a_clear_yes_after_the_read_back_lets_the_tool_run() -> None:
    handle, reached = _handler("confirm_booking", "book_appointment")
    fm = _confirm_fm(["The ten o'clock.", "Yes, that's right."],
                     {"node": "confirm_booking", "replies_before": 1})  # fmt: skip
    asyncio.run(handle({}, fm))
    assert len(reached) == 1 and reached[0].endswith("book_appointment")


def test_verification_uses_the_callers_spelling_over_what_the_llm_heard() -> None:
    # Live: Flux heard "Tesswell", the caller spelled T E S T W E L L, and gpt-oss sent the
    # misheard name. The gateway now gets the spelled one.
    script = {**HAPPY_BOOKING, "verify": [
        ("say", "Could you spell your name and give your date of birth?"),
        ("call", "verify_caller", {**JORDAN, "full_name": "Jordan Tesswell"}),
    ]}  # fmt: skip
    call = Call(script).run("Book me in.", "It's Jordan Tesswell, t e s t w e l l, born Jan 2.")
    verify = [body for tool, body in call.gateway.calls if tool == "verify_caller"]
    assert verify and verify[0]["full_name"] == "Jordan Testwell"


def test_when_the_spelling_fails_the_next_try_is_the_name_as_heard() -> None:
    # Live: the LLM heard "Testwell" right, but Flux heard the spelled letters as
    # "t e s d w e l l", so the spelled name failed. Its next try (the caller asked to check)
    # uses the name as heard; no extra attempt in between.
    verify = ("call", "verify_caller", JORDAN)  # "Jordan Testwell"
    script = {**HAPPY_BOOKING, "verify": [
        ("say", "Could you spell your name and give your date of birth?"), verify,
        ("say", "Sorry, that didn't match. Could you check your details?"), verify,
    ]}  # fmt: skip
    failed = (200, {"verified": False, "attempts_remaining": 1})
    call = Call(script, FakeGateway(verify_caller=[failed])).run(
        "Book me in.", "Jordan Testwell, t e s d w e l l, born Jan 2.", "That's right."
    )
    names = [body["full_name"] for tool, body in call.gateway.calls if tool == "verify_caller"]
    assert names == ["Jordan Tesdwell", "Jordan Testwell"]  # the spelling, then as heard
    assert call.fm.state["verified"] and "request" in call.nodes()


def test_the_same_failed_try_is_not_swapped_when_the_heard_name_failed_too() -> None:
    verify = ("call", "verify_caller", JORDAN)
    script = {**HAPPY_BOOKING, "verify": [
        ("say", "Could you spell your name?"), verify, ("say", "Check please?"), verify,
        ("say", "One more time?"), verify,
    ]}  # fmt: skip
    failed = (200, {"verified": False, "attempts_remaining": 2})
    call = Call(script, FakeGateway(verify_caller=[failed, failed, failed])).run(
        "Book me in.", "Jordan Testwell, t e s d w e l l, born Jan 2.", "Yes.", "Yes."
    )
    names = [body["full_name"] for tool, body in call.gateway.calls if tool == "verify_caller"]
    # Spelled, then heard; both failed, so the spelling (the caller's latest word) again.
    assert names == ["Jordan Tesdwell", "Jordan Testwell", "Jordan Tesdwell"]


# -- the caller naming an offered time makes the choice in code (D60) -------------------------

OFFERS_ONLY = {  # the LLM searches and offers, and never calls choose_slot itself
    **HAPPY_BOOKING,
    "offer_slots": [("call", "search_open_slots", {"date_from": "2030-03-05"}),
                    ("say", "I have 10 AM, 11 AM or 2 PM on Tuesday. Which works?")],
}  # fmt: skip


def test_naming_an_offered_time_chooses_it_and_the_runtime_reads_it_back() -> None:
    call = Call(OFFERS_ONLY).run("Book me in.", "The eleven o'clock, please.", "Yes.")
    assert call.fm.state["picked"]["slot_id"] == SLOTS[1]["slot_id"]  # 11, from the words
    assert READBACK.replace("10:00 AM", "11:00 AM") in call.tts.said
    # The LLM never ran on that turn: two runs in offer_slots (search, offer), none after.
    assert [n for n, _ in call.llm.seen].count("offer_slots") == 2
    assert call.gateway.tools_called()[-1] == "book_appointment"


def test_an_ambiguous_or_questioning_reply_is_left_to_the_llm() -> None:
    for said in ("Ten or eleven, either.", "Is ten the earliest?"):
        call = Call(OFFERS_ONLY).run("Book me in.", said)
        assert "slot_id" not in call.fm.state["picked"]
        assert call.nodes()[-1] == "offer_slots"
        assert [n for n, _ in call.llm.seen].count("offer_slots") == 3  # the LLM answers


def test_the_choice_needs_offers_first() -> None:
    script = {**OFFERS_ONLY, "offer_slots": [("say", "When would you like to come in?")]}
    call = Call(script).run("Book me in.", "At ten.")  # no day named, so nothing searched
    assert call.nodes()[-1] == "offer_slots" and "slot_id" not in call.fm.state["picked"]
    assert "search_open_slots" not in call.gateway.tools_called()
