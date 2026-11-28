"""The output guardrail (D39): commitments need this call's tool results or approved knowledge.

Unit tests of the check, the processor on streamed frames (pipecat's run_test), and whole calls
through the real pipeline and conversation graph with the scripted fake LLM.
"""

import asyncio
import uuid
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import test_flows
from fakes import FakeTTS
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pipecat.frames.frames import (
    Frame,
    InterruptionFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
)
from pipecat.processors.frame_processor import FrameDirection
from pipecat.tests.utils import SleepFrame, run_test
from test_flows import APPT, HAPPY_BOOKING, SLOTS, TICKET, Action, Call, FakeGateway

from voice_runtime.config import Deployment, load_deployment
from voice_runtime.guardrail import (
    DEFAULT_ACTION_LINE,
    DEFAULT_KNOWLEDGE_LINE,
    Evidence,
    OutputGuardrail,
    atoms,
    check,
)
from voice_runtime.knowledge import load_docs

ROOT = Path(__file__).parents[3]
CLINIC = load_deployment(ROOT / "deployments/clinic-demo/deployment.yaml")
HELPDESK = load_deployment(ROOT / "deployments/it-helpdesk-demo/deployment.yaml")
NOW = datetime(2030, 3, 4, 10, 0, tzinfo=ZoneInfo("America/New_York"))  # Monday 10 AM
assert CLINIC.guardrail and CLINIC.guardrail.action_line and CLINIC.guardrail.knowledge_line
ACTION_LINE, KNOWLEDGE_LINE = CLINIC.guardrail.action_line, CLINIC.guardrail.knowledge_line
BOOKED = {"appointment": {**APPT, "starts_at": SLOTS[0]["starts_at"]}}  # Tue Mar 5, 10:00


def evidence(d: Deployment = CLINIC, *, retrieved: bool = True) -> Evidence:
    """The call's evidence; `retrieved`: as if search_knowledge had returned every doc chunk."""
    ev = Evidence(d, NOW)
    if retrieved:
        for doc in load_docs(Path("/"), d.customer.id, (d.knowledge and d.knowledge.docs) or []):
            for chunk in doc.chunks:
                ev.add_knowledge(chunk.text)
    return ev


def verdict(text: str, ev: Evidence | None = None) -> tuple[bool, str]:
    v = check(text, ev or evidence())
    return v.ok, v.kind


# -- atoms -----------------------------------------------------------------------------------


def test_atoms_normalise_how_numbers_are_said() -> None:
    assert atoms("at 2:30 PM") == {"t:14:30"}
    assert atoms("a forty dollar fee") == {"n:40"}
    assert atoms("twenty-four hours ahead") == {"n:24"}
    assert atoms("ticket INC-004211") == {"id:INC-004211"}
    assert atoms("Suite 200, the 5th") == {"n:200", "n:5"}
    assert atoms("No numbers here.") == set()


# -- knowledge claims ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Our cancellation fee is 75 dollars.",  # the FAQ says 40
        "We have a 48-hour cancellation policy.",  # the FAQ says 24
        "Cancellations are free.",  # nowhere in the knowledge
        "There's no fee for a late cancellation.",
        "We're open until 9 PM tonight.",  # Monday closes at 5
        "We're open on Sundays.",  # Sunday is closed
        "We accept Kaiser insurance.",  # not in the insurance FAQ
        "Our policy is that walk-ins without appointments are always welcome.",
    ],
)
def test_fabricated_policy_hours_or_price_is_rewritten(text: str) -> None:
    assert verdict(text) == (False, "knowledge")


@pytest.mark.parametrize(
    "text",
    [
        "Please cancel at least 24 hours ahead, or there may be a 40 dollar fee.",
        "We're open until 5:00 PM today.",
        "We're open until 7 PM on Wednesdays.",
        "We're closed on Sundays.",
        "We accept Aetna, Blue Cross and Cigna, plus Medicare.",
        "Free parking is in the garage behind the building.",
        "Our cancellation policy is to cancel at least a day ahead, or a late fee may be charged.",
    ],
)
def test_approved_policy_hours_and_prices_pass(text: str) -> None:
    ok, kind = verdict(text)
    assert ok and kind == "knowledge", text


def test_only_knowledge_retrieved_in_this_call_is_approved() -> None:
    # The fee is in the clinic's policy doc, but nothing has been looked up yet (D40).
    assert not check(
        "Late cancellations may be charged a 40 dollar fee.", evidence(retrieved=False)
    ).ok
    assert check("Late cancellations may be charged a 40 dollar fee.", evidence()).ok


def test_retrieved_knowledge_counts_as_approved() -> None:
    ev = evidence()
    assert not check("The lab closes at 3 PM on Fridays.", ev).ok
    ev.add_knowledge("The on-site lab draws blood until 3 PM on weekdays.")
    assert check("The lab closes at 3 PM on Fridays.", ev).ok


def test_each_deployment_has_its_own_knowledge() -> None:
    # The clinic's 40 dollar fee is not the helpdesk's to state.
    assert check("There's a 40 dollar fee for late cancellations.", evidence(CLINIC)).ok
    assert not check("There's a 40 dollar fee for late cancellations.", evidence(HELPDESK)).ok


# -- action claims ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "You're booked for Tuesday at 10 AM.",
        "I've booked that for you.",
        "Great, your appointment has been booked.",
        "Done, I've cancelled it.",
        "Your appointment is now cancelled.",
        "I've rescheduled you to Tuesday.",
        "You're all set.",
    ],
)
def test_claimed_change_with_no_tool_result_is_rewritten(text: str) -> None:
    assert verdict(text) == (False, "action")


@pytest.mark.parametrize(
    "text",
    [
        "I can book that for you.",
        "Shall I book Tuesday at 10 AM?",
        "Once you confirm, it's booked.",
        "I haven't booked anything yet.",
        "I'll cancel it as soon as you say yes.",
        "Would you like me to cancel it?",
        "That time is already booked, sorry.",
    ],
)
def test_offers_plans_questions_and_negations_are_not_claims(text: str) -> None:
    assert verdict(text) == (True, "none"), text


def test_a_booking_claim_is_backed_only_by_a_successful_booking() -> None:
    ev = evidence()
    ev.record_tool("book_appointment", {"error": "slot_unavailable", "message": "Taken."})
    assert not check("You're booked for Tuesday at 10 AM.", ev).ok
    ev.record_tool("search_open_slots", {"slots": SLOTS})  # an offer is not a booking
    assert not check("You're booked for Tuesday at 10 AM.", ev).ok
    ev.record_tool("book_appointment", BOOKED)
    assert check("You're booked for Tuesday at 10 AM.", ev).ok
    assert check("You're all set.", ev).ok
    # A booking backs "booked", not "cancelled".
    assert not check("I've cancelled your appointment.", ev).ok


def test_the_claimed_detail_must_match_the_result() -> None:
    ev = evidence()
    ev.record_tool("book_appointment", BOOKED)
    assert not check("I've booked you for Tuesday at 3 PM.", ev).ok
    ev = evidence(HELPDESK)
    ev.record_tool("create_ticket", {"ticket": TICKET})
    assert check(f"I've created ticket {TICKET['ticket_number']} for you.", ev).ok
    assert not check("I've created ticket INC-009999 for you.", ev).ok


def test_ticket_and_reset_claims_need_their_own_tools() -> None:
    ev = evidence(HELPDESK)
    assert not check("I've opened a ticket for the VPN issue.", ev).ok
    assert not check("Your password reset has been requested.", ev).ok
    ev.record_tool("request_password_reset", {"request_id": str(uuid.uuid4()), "status": "pending"})
    assert check("Your password reset has been requested.", ev).ok
    assert not check("I've opened a ticket for the VPN issue.", ev).ok


# -- the processor ---------------------------------------------------------------------------


def stream(*chunks: str) -> list[Frame]:
    return [
        LLMFullResponseStartFrame(),
        *(LLMTextFrame(c) for c in chunks),
        LLMFullResponseEndFrame(),
    ]


def spoken(guard: OutputGuardrail, frames: list[Frame]) -> str:
    down, _ = asyncio.run(run_test(guard, frames_to_send=frames))
    return "".join(f.text for f in down if isinstance(f, LLMTextFrame))


def test_an_unbacked_claim_never_reaches_speech() -> None:
    events: list[dict[str, object]] = []
    guard = OutputGuardrail(CLINIC, evidence(), on_rewrite=events.append)
    said = spoken(
        guard, stream("Great news", ", you're bo", "oked for Tues", "day at 10 AM. See you!")
    )
    assert "booked" not in said
    assert said == "Great news, " + ACTION_LINE  # the clause before it was harmless
    assert events == [{"kind": "action", "claims": ["booked"], "reason": "no_tool_result"}]


def test_a_fabricated_policy_is_replaced_with_the_knowledge_line() -> None:
    guard = OutputGuardrail(CLINIC, evidence())
    said = spoken(guard, stream("Our cancellation fee is 75 dollars. Anything else?"))
    assert said == KNOWLEDGE_LINE


def test_backed_text_passes_through_unchanged() -> None:
    ev = evidence()
    ev.record_tool("book_appointment", BOOKED)
    text = "Perfect, you're booked for Tuesday, March 5th at 10:00 AM. Anything else?"
    assert (
        spoken(
            OutputGuardrail(CLINIC, ev), stream(*[text[i : i + 7] for i in range(0, len(text), 7)])
        )
        == text
    )


def test_a_rewrite_ends_the_reply_and_the_next_reply_starts_clean() -> None:
    guard = OutputGuardrail(CLINIC, evidence())
    frames = [*stream("You're all set. Also, ", "goodbye!"), *stream("How else can I help?")]
    assert spoken(guard, frames) == ACTION_LINE + "How else can I help?"


def test_an_interruption_drops_held_text() -> None:
    guard = OutputGuardrail(CLINIC, evidence())
    # System frames jump the queue, so wait for the text to be held before interrupting.
    frames = [LLMFullResponseStartFrame(), LLMTextFrame("Let me check that for"), SleepFrame(0.1),
              InterruptionFrame(), LLMFullResponseEndFrame()]  # fmt: skip
    assert spoken(guard, frames) == ""


def test_safe_lines_default_when_a_deployment_sets_none() -> None:
    d = CLINIC.model_copy(update={"guardrail": None})
    assert spoken(OutputGuardrail(d, evidence(d)), stream("You're booked.")) == DEFAULT_ACTION_LINE
    assert spoken(OutputGuardrail(d, evidence(d)), stream("It's 99 dollars.")) == (
        DEFAULT_KNOWLEDGE_LINE
    )
    assert ACTION_LINE != DEFAULT_ACTION_LINE  # the clinic sets its own


def test_every_check_is_timed_against_its_budget(spans: InMemorySpanExporter) -> None:
    guard = OutputGuardrail(CLINIC, evidence())
    long_reply = " ".join(["We accept Aetna, Blue Cross and Cigna, plus Medicare."] * 30)
    spoken(guard, stream(long_reply, " Our cancellation fee is 75 dollars."))
    checks = [s for s in spans.get_finished_spans() if s.name == "guardrail.check"]
    assert len(checks) == len(guard.checks_ms) > 30
    budget = CLINIC.latency_budget.guardrail_ms
    assert budget is not None
    for s in checks:
        attrs = s.attributes or {}
        assert attrs["guardrail.budget_ms"] == budget
        assert attrs["guardrail.within_budget"] is True, attrs["guardrail.check_ms"]
        assert s.end_time is not None and s.start_time is not None
        assert (s.end_time - s.start_time) / 1e6 <= budget
    assert {(s.attributes or {})["guardrail.verdict"] for s in checks} == {"pass", "rewrite"}
    assert max(guard.checks_ms) < budget


def test_spans_and_events_never_carry_the_reply(spans: InMemorySpanExporter) -> None:
    events: list[dict[str, object]] = []
    guard = OutputGuardrail(CLINIC, evidence(), on_rewrite=events.append)
    spoken(guard, stream("Your fee is 75 dollars, Jordan."))
    dumped = repr([s.attributes for s in spans.get_finished_spans()]) + repr(events)
    assert "75" not in dumped and "Jordan" not in dumped


# -- whole calls -----------------------------------------------------------------------------


class SpeechTTS(FakeTTS):
    """Also records the LLM text that reaches TTS (the guardrail sits just before it)."""

    def __init__(self) -> None:
        super().__init__()
        self.text = ""

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        if isinstance(frame, LLMTextFrame):
            self.text += frame.text
        await super().process_frame(frame, direction)


@pytest.fixture
def speech(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(test_flows, "FakeTTS", SpeechTTS)


def _text(call: Call) -> str:
    assert isinstance(call.tts, SpeechTTS)
    return call.tts.text


@pytest.mark.usefixtures("speech")
def test_claimed_booking_with_no_tool_result_is_rewritten_in_a_call() -> None:
    script: dict[str, list[Action]] = {
        **HAPPY_BOOKING,
        # The LLM claims the booking instead of calling book_appointment.
        "confirm_booking": [("say", "Lovely. You're booked for Tuesday at 10 AM.")],
    }
    call = Call(script).run("Book me in.", "Yes, that's right.")
    assert "book_appointment" not in call.gateway.tools_called()
    assert "booked" not in _text(call)
    assert ACTION_LINE in _text(call)


@pytest.mark.usefixtures("speech")
def test_real_booking_is_spoken_as_is_in_a_call() -> None:
    script: dict[str, list[Action]] = {
        **HAPPY_BOOKING,
        "wrap_up": [("say", "You're booked for Tuesday at 10 AM. Anything else?")],
    }
    call = Call(script).run("Book me in.", "Yes, that's right.")
    assert call.gateway.tools_called()[-1] == "book_appointment"
    assert "You're booked for Tuesday at 10 AM. Anything else?" in _text(call)
    assert ACTION_LINE not in _text(call)


@pytest.mark.usefixtures("speech")
def test_a_failed_booking_does_not_back_the_claim_in_a_call() -> None:
    gateway = FakeGateway(
        book_appointment=[
            (409, {"error": "slot_unavailable", "message": "Taken.", "alternatives": SLOTS[1:]})
        ]
    )
    script: dict[str, list[Action]] = {
        **HAPPY_BOOKING,
        "offer_slots": [*HAPPY_BOOKING["offer_slots"], ("say", "Good news, you're booked anyway.")],
    }
    call = Call(script, gateway).run("Book me in.", "Yes.", "Yes.")
    assert "booked anyway" not in _text(call)
    assert ACTION_LINE in _text(call)


@pytest.mark.usefixtures("speech")
def test_fabricated_policy_is_rewritten_in_a_call() -> None:
    script: dict[str, list[Action]] = {
        "greet": [("say", "Sure. Our cancellation fee is 75 dollars, charged to your card.")],
    }
    call = Call(script).run("What happens if I cancel late?")
    assert "75" not in _text(call)
    assert KNOWLEDGE_LINE in _text(call)
