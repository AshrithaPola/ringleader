"""The tool log decides what a call changed (D56); the crew's text is checked against it."""

from datetime import UTC, datetime

import pytest

from postcall_models import CallEvent, CrewResult, ToolEvent
from postcall_models.grounding import changed_records, claims_in, contradictions, done, facts

AT = datetime(2026, 3, 2, 15, 0, tzinfo=UTC)


def ev(
    tool: str, outcome: str = "ok", claims: tuple[str, ...] = (), changes: bool = False
) -> ToolEvent:
    return ToolEvent(tool=tool, outcome=outcome, at=AT, changes_records=changes or bool(claims),
                     backs_claims=list(claims))  # fmt: skip


VERIFY = ev("verify_caller")
BOOKED = ev("book_appointment", claims=("booked",))
BOOK_FAILED = ev("book_appointment", "slot_taken", claims=("booked",))


@pytest.mark.parametrize(
    ("text", "claims"),
    [
        ("Appointment booked for Tuesday at 10 AM.", ["booked"]),
        ("The caller was scheduled with Dr. Okafor.", ["booked"]),
        ("Booking confirmed.", ["booked"]),
        ("Confirmed the caller's date of birth.", []),
        ("The booking was confirmed for Tuesday.", ["booked"]),
        ("The caller wanted to book a check-up but nothing was booked.", []),
        ("Nothing was booked.", []),
        ("The appointment was not booked.", []),
        ("The caller asked to be scheduled.", []),
        ("The 10 AM slot was already booked, so Ava offered 11.", []),
        ("Ava offered to book Tuesday; the caller will call back.", []),
        ("Tried to book; the slot was taken.", []),
        ("The appointment was rescheduled to Friday.", ["rescheduled"]),
        ("Ava moved the appointment to Friday.", ["rescheduled"]),
        ("The appointment was cancelled.", ["cancelled"]),
        ("The caller wanted to cancel but changed their mind.", []),
        ("A ticket was opened for the VPN issue.", ["ticket_created"]),
        ("Ava created ticket INC-004211.", ["ticket_created"]),
        (
            "The caller asked about a ticket they opened last week, but nothing new.",
            [],
        ),
        ("A password reset was sent to the employee's phone.", ["reset_requested"]),
        ("The caller requested a password reset.", []),
        ("Emergency: the caller was told to call 911.", []),
    ],
)
def test_claims_are_actions_stated_as_done(text: str, claims: list[str]) -> None:
    assert claims_in(text) == claims


def test_only_a_successful_tool_backs_a_claim() -> None:
    assert done([VERIFY, BOOKED]) == ["booked"]
    assert done([VERIFY, BOOK_FAILED]) == []
    assert changed_records([VERIFY, BOOKED]) and not changed_records([VERIFY, BOOK_FAILED])
    assert not changed_records([ev("search_open_slots")])


def test_facts_say_what_changed_and_what_was_only_tried() -> None:
    assert "Record changes that succeeded: book_appointment (so: booked)" in facts([BOOKED])
    nothing = facts([VERIFY, BOOK_FAILED])
    assert nothing.startswith("No record was changed in this call")
    assert "Tried but did not succeed: book_appointment (slot_taken)." in nothing
    assert facts([]).startswith("No record was changed")


def test_a_booking_claim_with_no_successful_booking_is_flagged() -> None:
    texts = {"summary.outcome": "Appointment booked", "followup.body": "See you Tuesday!"}
    assert contradictions(texts, [VERIFY, BOOK_FAILED]) == [
        "summary.outcome says booked, but no tool that backs it succeeded"
    ]
    assert contradictions(texts, [VERIFY, BOOKED]) == []
    assert (
        contradictions({"summary.outcome": "No booking made", "followup.subject": None}, []) == []
    )


def test_a_result_stored_before_grounding_still_loads() -> None:
    stored = {
        "call_id": "c1", "customer_id": "clinic-demo", "crew_version": "crew-1",
        "summary": {"intent": "book", "outcome": "booked", "resolved": True,
                    "escalation_reason": None, "sentiment": "neutral", "summary": "x"},
        "qa": {"checks": [], "score": None, "failed": []},
        "followup": {"channel": "sms", "subject": None, "body": "x"},
        "usage": {"model": "m", "input_tokens": 0, "output_tokens": 0, "requests": 0, "usd": 0,
                  "source": "estimate"},
    }  # fmt: skip
    r = CrewResult.model_validate(stored)
    assert r.grounding.done == [] and r.grounding.contradictions == []
    old_event = ToolEvent.model_validate({"tool": "t", "outcome": "ok", "at": AT.isoformat()})
    assert old_event.changes_records is False and old_event.backs_claims == []


def test_a_check_applies_only_when_the_log_shows_its_kind_of_tool() -> None:
    from postcall_models import ChecklistItem

    gated = ev("find_patient_appointments")
    gated = gated.model_copy(update={"requires_verified_caller": True})
    changes = ChecklistItem(id="read_back", check="x", applies_when="changes_attempted")
    verified = ChecklistItem(id="v", check="x", applies_when="verified_tools_used")
    always = ChecklistItem(id="e", check="x")
    assert not changes.applies([VERIFY]) and changes.applies([BOOK_FAILED])
    assert not verified.applies([VERIFY]) and verified.applies([gated])
    assert always.applies([])


# -- the runtime's call events (D76) ---------------------------------------------------------


def test_facts_name_a_transfer_the_transcript_cannot_show() -> None:
    started = CallEvent(kind="transfer", name="warm", outcome="started", at=AT,
                        reason="caller_requested")  # fmt: skip
    failed = CallEvent(kind="transfer", name="cold", outcome="failed", at=AT)
    tool = CallEvent(kind="tool", name="escalate_to_human", outcome="ok", at=AT)
    text = facts([VERIFY], [tool, started, failed])
    assert "A warm transfer to a person (reason: caller_requested) was started" in text
    assert "A cold transfer to a person failed" in text
    assert "escalate_to_human" not in text  # tool events are in the call_events block
    assert "transfer" not in facts([VERIFY])
