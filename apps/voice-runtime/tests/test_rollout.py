"""Staged rollout on the runtime side (D46). The gateway enforces the mode (its rollout tests);
here: the client waits long enough for an assisted write, the caller hears why it's quiet, and
a write that was routed, rejected or timed out never lets Ava say it's done."""

import asyncio
import uuid
from datetime import datetime
from typing import Any

import httpx
from test_flows import APPT, CLINIC, HAPPY_BOOKING, OPEN, SLOTS, Call, FakeGateway

from voice_runtime.flows import HOLD_LINE
from voice_runtime.gateway import TIMEOUT_S, GatewayClient, GatewaySettings, hold_seconds
from voice_runtime.guardrail import check
from voice_runtime.pipeline import system_prompt
from voice_runtime.transcripts import Transcript

SHADOW = CLINIC.model_copy(update={"rollout_mode": "shadow"})
ASSISTED = CLINIC.model_copy(update={"rollout_mode": "assisted", "rollout_approval_timeout_s": 30})
ROUTED = (
    202,
    {"error": "routed_to_human", "message": "This change was passed to the team, not made."},
)
REJECTED = (409, {"error": "write_rejected", "message": "The team didn't approve this change."})
TIMED_OUT = (408, {"error": "approval_timeout", "message": "No one could approve this in time."})
BOOKED = "You're booked for Tuesday at 10 AM with Dr. Okafor."


def test_every_deployment_says_its_mode_and_defaults_to_full() -> None:
    assert CLINIC.rollout_mode == "full"  # set explicitly in deployment.yaml
    assert type(CLINIC).model_fields["rollout_mode"].default == "full"


def test_only_assisted_deployments_hold() -> None:
    assert hold_seconds(CLINIC) is None
    assert hold_seconds(SHADOW) is None
    assert hold_seconds(ASSISTED) == 30.0


def _client(hold_s: float | None, seen: list[tuple[str, Any]]) -> GatewayClient:
    def answer(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path.rsplit("/", 1)[-1], request.extensions["timeout"]["read"]))
        if request.url.path.endswith("book_appointment"):
            return httpx.Response(200, json={"appointment": APPT})
        return httpx.Response(200, json={"slots": SLOTS})

    return GatewayClient(
        GatewaySettings("http://gateway.test", "t" * 32),
        str(uuid.uuid4()),
        http=httpx.AsyncClient(transport=httpx.MockTransport(answer), timeout=TIMEOUT_S),
        hold_s=hold_s,
    )


def test_an_assisted_write_may_wait_for_its_approval_and_a_read_may_not() -> None:
    book = {"slot_id": SLOTS[0]["slot_id"], "idempotency_key": "key-0001"}

    async def go() -> list[tuple[str, Any]]:
        seen: list[tuple[str, Any]] = []
        client = _client(30.0, seen)
        await client.call("search_open_slots", {"date_from": "2030-03-05"})
        await client.call("book_appointment", book)
        await _client(None, seen).call("book_appointment", book)  # full: no hold
        return seen

    assert asyncio.run(go()) == [
        ("search_open_slots", TIMEOUT_S),
        ("book_appointment", TIMEOUT_S + 30.0),
        ("book_appointment", TIMEOUT_S),
    ]


def test_shadow_a_routed_booking_stays_put_and_backs_no_claim() -> None:
    call = Call(HAPPY_BOOKING, FakeGateway(book_appointment=[ROUTED]), d=SHADOW)
    call.run("I'd like to book a check-up.", "Yes, that's right.")
    assert call.gateway.tools_called()[-1] == "book_appointment"
    assert "wrap_up" not in call.nodes()  # not done: the LLM tells the caller the team follows up
    assert HOLD_LINE not in call.tts.said  # nothing waits in shadow
    ev = call.flow.evidence
    assert not check(BOOKED, ev).ok
    assert check(BOOKED, ev).reason == "no_tool_result"
    assert check("I've passed that to the team, and someone will call you to confirm.", ev).ok


def test_assisted_the_caller_hears_the_hold_line_then_the_approved_booking() -> None:
    call = Call(HAPPY_BOOKING, d=ASSISTED)
    call.run("I'd like to book a check-up.", "Yes, that's right.")
    assert call.nodes()[-1] == "wrap_up"
    assert call.tts.said.count(HOLD_LINE) == 1
    assert check(BOOKED, call.flow.evidence).ok  # approved and made: the booking backs it


def test_the_hold_line_is_in_the_transcript() -> None:
    call = Call(HAPPY_BOOKING, d=ASSISTED)
    spoken: list[tuple[str, str]] = []
    call.flow.on_spoken = lambda text, kind: spoken.append((text, kind))
    call.run("I'd like to book a check-up.", "Yes, that's right.")
    assert spoken == [(HOLD_LINE, "hold")]
    t = Transcript(call_id="c", customer_id="clinic-demo", channel="phone")
    turn = t.add_spoken(HOLD_LINE, "hold")
    assert (turn.role, turn.text, turn.metadata) == ("agent", HOLD_LINE, {"hold": True})


def test_assisted_a_rejected_or_expired_booking_backs_no_claim() -> None:
    for refusal in (REJECTED, TIMED_OUT):
        call = Call(HAPPY_BOOKING, FakeGateway(book_appointment=[refusal]), d=ASSISTED)
        call.run("I'd like to book a check-up.", "Yes, that's right.")
        assert HOLD_LINE in call.tts.said
        assert "wrap_up" not in call.nodes()
        assert not check(BOOKED, call.flow.evidence).ok


def test_full_says_no_hold_line() -> None:
    call = Call(HAPPY_BOOKING).run("I'd like to book a check-up.", "Yes, that's right.")
    assert HOLD_LINE not in call.tts.said


def test_the_prompt_explains_staged_writes_only_when_there_are_any() -> None:
    now: datetime = OPEN
    rule = "Some changes go to the team before they happen."
    assert rule not in system_prompt(CLINIC, now)
    assert rule in system_prompt(SHADOW, now)
    assert rule in system_prompt(ASSISTED, now)
