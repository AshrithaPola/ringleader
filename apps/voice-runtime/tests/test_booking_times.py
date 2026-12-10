"""Booking from real slots only (D63): the day the caller names is searched in code, and the
model may say only dates and times this call offered.

The call tests replay the live runs of 2026-12-09 that failed (entity_correction, interruption,
slot_taken), with the scripted LLM saying what gpt-oss said where it still gets the chance.
"""

from datetime import date, datetime
from typing import Any

import pytest
import test_flows
from pipecat.frames.frames import (
    Frame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
)
from test_flows import CLINIC, JORDAN, SLOTS, TZ, Action, Call, FakeGateway, _slot
from test_guardrail import SpeechTTS, spoken

from voice_runtime.flows import wants_new_booking
from voice_runtime.guardrail import DEFAULT_TIME_LINE, Evidence, OutputGuardrail, check
from voice_runtime.readback import match_time, offer_line, only_yes
from voice_runtime.spoken_dates import named_day, stated_days, stated_times

MONDAY = date(2030, 3, 4)
TIME_LINE = (CLINIC.guardrail and CLINIC.guardrail.time_line) or DEFAULT_TIME_LINE
OFFER = "On Tuesday, March 5th, I have 10:00 AM, 11:00 AM or 2:00 PM. Which works best for you?"
READBACK = "Just to confirm: Tuesday, March 5th at {} with Dr. Adaeze Okafor. Shall I book that?"
# What gpt-oss said live instead of searching (entity_correction, rounds 1 and 2).
MORNING_OR_AFTERNOON = (
    "Sure, do you have a preferred time on Tuesday, such as morning or afternoon?"
)


@pytest.fixture(autouse=True)
def speech(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(test_flows, "FakeTTS", SpeechTTS)


def _booked(call: Call) -> list[dict[str, Any]]:
    return [body for tool, body in call.gateway.calls if tool == "book_appointment"]


def _searches(call: Call) -> list[dict[str, Any]]:
    return [body for tool, body in call.gateway.calls if tool == "search_open_slots"]


def _llm_text(call: Call) -> str:
    assert isinstance(call.tts, SpeechTTS)
    return call.tts.text


# -- the caller's words ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("said", "day"),
    [
        ("Tuesday, please.", (date(2030, 3, 5), None)),
        ("Tuesday morning if you have it.", (date(2030, 3, 5), "morning")),
        ("Monday.", (MONDAY, None)),  # today's own weekday is today
        ("Not Tuesday, Wednesday.", (date(2030, 3, 6), None)),
        ("Tomorrow afternoon?", (date(2030, 3, 5), "afternoon")),
        ("March 5th", (date(2030, 3, 5), None)),
        ("the fifth of March", (date(2030, 3, 5), None)),
        ("How about March twenty-first?", (date(2030, 3, 21), None)),
        ("February 1st", (date(2031, 2, 1), None)),  # past this year: next year's
        # A date of birth is never a day to book.
        ("Jordan Testwell, T E S T W E L L. Born January third, no, sorry, January second, 1980.",
         None),
        ("My birthday is March 9th.", None),
        ("Not ten. Eleven is better.", None),
        ("Wait. No. The afternoon one.", None),
    ],
)  # fmt: skip
def test_named_day_is_the_day_the_caller_asks_for(said: str, day: Any) -> None:
    assert named_day(said, MONDAY) == day


@pytest.mark.parametrize(
    ("said", "times"),
    [
        # interruption, live: a time nobody offered, in a question.
        ("Could you tell me the exact afternoon time you prefer on Tuesday, for example two "
         "thirty PM?", [(2, 30, "pm")]),
        ("We have three afternoon slots on Tuesday, March fifth: 10 AM, 11 AM, or 2 PM.",
         [(10, 0, "am"), (11, 0, "am"), (2, 0, "pm")]),
        ("On Tuesday I have 10 or 11 AM.", [(10, 0, None), (11, 0, "am")]),
        ("ten, eleven or two in the afternoon", [(10, 0, None), (11, 0, None), (2, 0, "pm")]),
        ("Your appointment is set for Tuesday at eleven a.m.", [(11, 0, "am")]),
        ("I don't have anything at 9 AM.", []),  # "not that one" commits to nothing
        ("I found 3 openings.", []),
        ("One moment, please.", []),
        ("March 5, 10 AM", [(10, 0, "am")]),  # the 5 is the day of the month
    ],
)  # fmt: skip
def test_stated_times_are_the_clock_times_a_reply_commits_to(said: str, times: Any) -> None:
    assert stated_times(said) == times


def test_stated_days() -> None:
    assert stated_days("Tuesday, March fifth, or tomorrow.", MONDAY) == [
        ("weekday", 1), ("day", date(2030, 3, 5)), ("date", (3, 5))
    ]  # fmt: skip
    assert stated_days("Not Wednesday, sorry.", MONDAY) == []


def test_a_part_of_the_day_picks_the_only_offered_time_in_it() -> None:
    offered = {s["slot_id"]: s for s in SLOTS}  # 10, 11 and 2 PM
    tz = "America/New_York"
    assert (
        match_time("Wait. No. The afternoon one.", offered, "starts_at", tz) == SLOTS[2]["slot_id"]
    )
    assert match_time("The morning one.", offered, "starts_at", tz) is None  # two fit
    assert match_time("Not the afternoon, the morning.", offered, "starts_at", tz) is None


def test_the_offer_line_says_the_slots_own_times() -> None:
    assert offer_line(SLOTS, "starts_at", "America/New_York") == OFFER


# -- the day is searched in code (1a) ----------------------------------------------------------

ENTITY_CORRECTION: dict[str, list[Action]] = {
    "greet": [("call", "start_verification", {})],
    "verify": [("call", "verify_caller", JORDAN)],
    "request": [("say", "Would you like to book a new appointment, or change one?"),
                ("call", "book", {})],
    # Live, gpt-oss asked this before any search. It no longer gets the turn to ask it.
    "offer_slots": [("say", MORNING_OR_AFTERNOON)],
    "confirm_booking": [("call", "book_appointment", {"reason": "visit"})],
    "wrap_up": [("say", "You're booked for 11 AM. Anything else?"), ("call", "end_call", {})],
}  # fmt: skip


def test_entity_correction_a_day_named_in_the_request_is_searched_and_offered() -> None:
    call = Call(ENTITY_CORRECTION).run(
        "I need to book a visit.", "Tuesday, please.", "Not ten. Eleven is better.", "Yes, eleven."
    )
    # Searched in code for the day named, and the runtime said the slots' own times.
    assert _searches(call) == [{"date_from": "2030-03-05", "date_to": "2030-03-05", "limit": 5}]
    assert OFFER in call.tts.said
    assert MORNING_OR_AFTERNOON not in _llm_text(call)
    assert "offer_slots" not in [n for n, _ in call.llm.seen]  # the LLM never ran there
    # "Not ten. Eleven is better." chose 11 in code; "Yes, eleven" booked it, in code (D67).
    assert READBACK.format("11:00 AM") in call.tts.said
    assert [b["slot_id"] for b in _booked(call)] == [SLOTS[1]["slot_id"]]
    assert "confirm_booking" not in [n for n, _ in call.llm.seen]


# What gpt-oss said live in `request` on the re-run, never taking the book choice (D66).
LEAKED = ("Sure, do you have a preferred time on Tuesday? What time on Tuesday works best for "
          "you? We'll book you for Tuesday, March ... (need date).")  # fmt: skip
NO_BOOK_CHOICE: dict[str, list[Action]] = {
    **ENTITY_CORRECTION,
    "request": [("say", "Great. What date and time would you like for your visit?"),
                ("say", LEAKED)],
}  # fmt: skip


def test_rerun_a_day_named_before_the_book_choice_is_searched_and_offered() -> None:
    call = Call(NO_BOOK_CHOICE).run(
        "I need to book a visit.", "Tuesday, please.", "Not ten. Eleven is better.", "Yes, eleven."
    )
    assert _searches(call) == [{"date_from": "2030-03-05", "date_to": "2030-03-05", "limit": 5}]
    assert OFFER in call.tts.said
    assert LEAKED not in _llm_text(call)  # the LLM didn't get the turn after "Tuesday"
    assert call.fm.state["request_label"] == "book an appointment"
    assert READBACK.format("11:00 AM") in call.tts.said
    assert [b["slot_id"] for b in _booked(call)] == [SLOTS[1]["slot_id"]]


def test_without_asking_to_book_a_day_in_the_request_is_left_to_the_llm() -> None:
    script = {**NO_BOOK_CHOICE, "request": [("say", "How can I help?"), ("say", "I see.")]}
    call = Call(script).run("Hi there.", "Tuesday, please.")
    assert _searches(call) == []
    assert "I see." in _llm_text(call)


def test_a_caller_moving_an_appointment_is_never_booked_from_a_named_day() -> None:
    script = {**NO_BOOK_CHOICE, "request": [("say", "Sure."), ("say", "Which one?")]}
    call = Call(script).run("I need to move my booking.", "Tuesday, please.")
    assert _searches(call) == []
    assert call.nodes()[-1] == "request"


@pytest.mark.parametrize(
    ("said", "wants"),
    [
        (["I need to book a visit."], True),
        (["Can you schedule me for a checkup?"], True),
        (["I'd like a new appointment."], True),
        (["I need to reschedule."], False),
        (["Book... actually no, cancel my Tuesday one."], False),
        (["I booked last week and need to change it."], False),
        (["Hi, it's Jordan."], False),
    ],
)
def test_wants_new_booking(said: list[str], wants: bool) -> None:
    assert wants_new_booking(said) is wants


def test_a_day_and_time_in_one_reply_goes_straight_to_the_read_back() -> None:
    call = Call(ENTITY_CORRECTION).run("I need to book a visit.", "Tuesday at ten.", "Yes.")
    assert READBACK.format("10:00 AM") in call.tts.said
    assert OFFER not in call.tts.said  # nothing to choose between: the read-back asks
    assert _booked(call)[0]["slot_id"] == SLOTS[0]["slot_id"]


def test_a_day_named_in_the_offer_node_is_searched_with_its_part_of_day() -> None:
    script = {**ENTITY_CORRECTION, "offer_slots": [("say", "When would you like to come in?")]}
    afternoon = [_slot(14)]
    gateway = FakeGateway(search_open_slots=[(200, {"slots": afternoon})])
    call = Call(script, gateway).run("Book me in.", "Book.", "Tuesday afternoon?")
    assert _searches(call) == [
        {"date_from": "2030-03-05", "date_to": "2030-03-05", "part_of_day": "afternoon", "limit": 5}
    ]
    # The one time found, said by the runtime; the question mark doesn't stop the search.
    assert "On Tuesday, March 5th, I have 2:00 PM. Which works best for you?" in call.tts.said
    assert call.fm.state["offers"]["slots"].keys() == {afternoon[0]["slot_id"]}


def test_a_day_with_nothing_open_nor_near_it_goes_to_the_llm_to_say_so() -> None:
    script = {**ENTITY_CORRECTION, "offer_slots": [
        ("say", "Nothing is open on Tuesday. Would another day suit you?")]}  # fmt: skip
    gateway = FakeGateway(search_open_slots=[(200, {"slots": []}), (200, {"slots": []})])
    call = Call(script, gateway).run("Book me in.", "Tuesday, please.")
    assert len(_searches(call)) == 2  # the day, then the days around it (D74)
    # A searched day may be named even with nothing found on it.
    assert "Nothing is open on Tuesday" in _llm_text(call)
    assert call.nodes()[-1] == "offer_slots"


def _slot_on(day: int, hour: int) -> dict[str, Any]:
    return {**_slot(hour), "starts_at": f"2030-03-{day:02d}T{hour:02d}:00:00-05:00",
            "ends_at": f"2030-03-{day:02d}T{hour:02d}:30:00-05:00"}  # fmt: skip


NEAREST = ("There's nothing open on Friday, March 8th. The nearest days with openings are "
           "Tuesday, March 5th and Thursday, March 7th. Would one of those work?")  # fmt: skip


def test_no_availability_the_runtime_says_the_nearest_days_with_openings() -> None:
    """D74: nothing on Friday, so one search of the week either side, and the runtime names
    the two nearest days with openings instead of the call stalling. Tuesday and Monday are
    both three days off; the earlier one wins."""
    script = {**ENTITY_CORRECTION, "offer_slots": [("say", "Which day would you like?")]}
    around = [_slot_on(5, 10), _slot_on(7, 14), _slot_on(11, 9), _slot_on(13, 9)]
    gateway = FakeGateway(search_open_slots=[(200, {"slots": []}), (200, {"slots": around})])
    call = Call(script, gateway).run("Book me in.", "Friday, please.")
    first, nearby = _searches(call)
    assert (first["date_from"], first["date_to"]) == ("2030-03-08", "2030-03-08")
    assert (nearby["date_from"], nearby["date_to"]) == ("2030-03-04", "2030-03-15")
    assert NEAREST in call.tts.said
    assert "Which day would you like?" not in _llm_text(call)  # no LLM run that turn


def test_no_availability_then_a_nearest_day_is_searched_and_offered() -> None:
    script = {**ENTITY_CORRECTION, "offer_slots": [("say", "Which day would you like?")]}
    around = [_slot_on(7, 14), _slot_on(11, 9)]
    gateway = FakeGateway(search_open_slots=[
        (200, {"slots": []}), (200, {"slots": around}), (200, {"slots": [_slot_on(7, 14)]})])  # fmt: skip
    call = Call(script, gateway).run("Book me in.", "Friday, please.", "Thursday then.")
    assert len(_searches(call)) == 3
    assert "On Thursday, March 7th, I have 2:00 PM." in " ".join(call.tts.said)


def test_a_failed_search_leaves_the_turn_to_the_llm() -> None:
    script = {**ENTITY_CORRECTION, "offer_slots": [("say", "Sorry, let me try that again.")]}
    refused = (422, {"error": "invalid_request", "message": "date_to before date_from"})
    gateway = FakeGateway(search_open_slots=[refused])
    call = Call(script, gateway).run("Book me in.", "Tuesday, please.")
    assert "Sorry, let me try that again." in _llm_text(call)


def test_a_date_of_birth_in_the_verify_reply_is_not_searched() -> None:
    script = {**ENTITY_CORRECTION, "request": [("call", "book", {})],
              "offer_slots": [("say", "When would you like to come in?")]}  # fmt: skip
    call = Call(script).run("Book me in.")
    assert _searches(call) == []
    assert "When would you like to come in?" in _llm_text(call)


# -- the read-back accepts another offered time (interruption) ---------------------------------

INTERRUPTION: dict[str, list[Action]] = {
    **ENTITY_CORRECTION,
    "request": [("say", "What day and time would you like?"), ("call", "book", {})],
    "wrap_up": [("call", "end_call", {})],
}


def test_interruption_the_afternoon_one_during_the_read_back_is_read_back_and_booked() -> None:
    call = Call(INTERRUPTION).run(
        "Book me in, please.", "Tuesday at ten.", "Wait. No. The afternoon one.", "Yes. Two PM."
    )
    assert READBACK.format("10:00 AM") in call.tts.said
    assert READBACK.format("2:00 PM") in call.tts.said  # chosen from "the afternoon one"
    assert [b["slot_id"] for b in _booked(call)] == [SLOTS[2]["slot_id"]]


def test_yes_naming_the_time_just_read_back_books_it_without_reading_it_again() -> None:
    call = Call(INTERRUPTION).run("Book me in.", "Tuesday at ten.", "Yes, ten.")
    assert call.tts.said.count(READBACK.format("10:00 AM")) == 1
    assert [b["slot_id"] for b in _booked(call)] == [SLOTS[0]["slot_id"]]


# -- slot taken: the alternatives, then the booking --------------------------------------------


def test_slot_taken_offers_only_the_alternatives_and_books_one() -> None:
    taken = (409, {"error": "slot_unavailable", "message": "That time was just taken.",
                   "alternatives": SLOTS[1:]})  # fmt: skip
    book = ("call", "book_appointment", {})
    script = {**INTERRUPTION, "confirm_booking": [book, book], "offer_slots": [
        ("say", "Sorry, that time was just taken. I have 11 AM or 2 PM. Which works?")]}  # fmt: skip
    call = Call(script, FakeGateway(book_appointment=[taken])).run(
        "I need an appointment.", "Tuesday at ten.", "Yes.", "Eleven is fine.", "Yes, book it."
    )
    assert "I have 11 AM or 2 PM" in _llm_text(call)  # offered: the guardrail lets it through
    assert [b["slot_id"] for b in _booked(call)] == [SLOTS[0]["slot_id"], SLOTS[1]["slot_id"]]
    assert call.nodes()[-1] == "wrap_up"


# -- the guardrail: only offered dates and times (1b) ------------------------------------------


def offered(*hours: int, strict: bool = True) -> Evidence:
    ev = Evidence(CLINIC, datetime(2030, 3, 4, 10, 0, tzinfo=TZ))
    for hour in hours:
        ev.add_offered_time(_slot(hour)["starts_at"])
    ev.offered_times_only = strict
    return ev


@pytest.mark.parametrize(
    ("said", "hours", "kinds"),
    [
        (MORNING_OR_AFTERNOON, (), ["date"]),  # entity_correction: Tuesday, before any search
        # interruption, live: a made-up half hour, as a question
        ("Could you tell me the exact afternoon time you prefer on Tuesday, for example two "
         "thirty PM?", (10, 11, 14), ["time"]),
        ("We'll set your appointment for Tuesday, March fifth at two thirty.", (10, 11, 14),
         ["time"]),
        ("How about Wednesday at 10 AM?", (10, 11, 14), ["date"]),  # the right hour, wrong day
        ("I could also do 9 AM.", (10, 11, 14), ["time"]),
        ("Or tomorrow at noon?", (), ["date", "time"]),
    ],
)  # fmt: skip
def test_a_date_or_time_nobody_offered_is_rewritten(
    said: str, hours: tuple[int, ...], kinds: list[str]
) -> None:
    v = check(said, offered(*hours))
    assert (v.ok, v.kind, v.reason) == (False, "time", "time_not_offered")
    assert v.source == {"ungrounded": kinds}


@pytest.mark.parametrize(
    "said",
    [
        "We have three afternoon slots on Tuesday, March fifth: 10 AM, 11 AM, or 2 PM.",
        "On Tuesday I have 10 or 11 AM. Which works?",
        "Tomorrow at eleven?",
        "I don't have anything at 9 AM, sorry.",
        "Which day would suit you?",
    ],
)
def test_offered_dates_and_times_pass(said: str) -> None:
    assert check(said, offered(10, 11, 14)).ok


def test_opening_hours_in_a_booking_node_are_not_held_to_offers() -> None:
    # Not a time offered: the hours, which the runtime says from config (D79).
    v = check("We open at 8 AM on Tuesdays.", offered(10, 11, 14))
    assert (v.ok, v.kind) == (False, "hours")


def test_outside_booking_nodes_dates_and_times_are_not_held_to_offers() -> None:
    assert check(MORNING_OR_AFTERNOON, offered(strict=False)).ok


def test_a_searched_day_may_be_named_with_nothing_offered_on_it() -> None:
    ev = offered()
    ev.add_searched_day(date(2030, 3, 6))
    assert check("There's nothing open on Wednesday, I'm afraid.", ev).ok
    assert not check("There's nothing open on Wednesday at 4:30 PM.", ev).ok


def test_the_rewrite_says_the_time_line_and_records_the_category() -> None:
    events: list[dict[str, object]] = []
    guard = OutputGuardrail(CLINIC, offered(10, 11, 14), on_rewrite=events.append)
    frames: list[Frame] = [LLMFullResponseStartFrame(), LLMTextFrame("Sure. "),
                           LLMTextFrame("Would two thirty PM work?"), LLMFullResponseEndFrame()]  # fmt: skip
    said = spoken(guard, frames)
    assert said == "Sure. " + TIME_LINE
    assert events == [{
        "kind": "time", "claims": ["time"], "reason": "time_not_offered",
        "source": {"shape": "question", "words": 5, "after_spoken": True, "ungrounded": ["time"]},
    }]  # fmt: skip


def test_the_flow_sets_offered_times_only_by_node_and_records_each_offer() -> None:
    call = Call(ENTITY_CORRECTION).run("Book me in.", "Tuesday, please.")
    ev = call.flow.evidence
    assert ev.offered_times_only  # offer_slots
    assert {w.hour for w in ev.offered_times} == {10, 11, 14}
    assert ev.searched_days == {date(2030, 3, 5)}
    call.flow.on_node_entered("request")
    assert not ev.offered_times_only


def test_in_a_call_an_unoffered_time_never_reaches_speech() -> None:
    script = {**INTERRUPTION, "confirm_booking": [
        ("say", "Could you tell me the exact afternoon time you prefer, for example two thirty PM?")
    ]}  # fmt: skip
    call = Call(script).run("Book me in.", "Tuesday at ten.", "Hmm, something later maybe.")
    assert "two thirty" not in _llm_text(call)
    assert TIME_LINE in _llm_text(call)


# -- a short yes to the read-back books in code (D67) ------------------------------------------

# What gpt-oss said live to "Yeah." on 2026-12-09 (slot_taken), with no book_appointment call.
CLAIMED = "Great, you're booked for Tuesday."
SLOT_TAKEN_LIVE: dict[str, list[Action]] = {
    **ENTITY_CORRECTION,
    "confirm_booking": [("say", CLAIMED)],
    "offer_slots": [("say", "Sorry, that one just went. I have 11:00 AM or 2:00 PM.")],
}


def test_slot_taken_live_yeah_to_the_read_back_books_in_code_and_offers_the_alternatives() -> None:
    alternatives = [SLOTS[1], SLOTS[2]]
    taken = (409, {"error": "slot_unavailable", "message": "Taken.", "alternatives": alternatives})
    gateway = FakeGateway(book_appointment=[taken])
    call = Call(SLOT_TAKEN_LIVE, gateway).run("I need an appointment.", "Tuesday at ten.", "Yeah.")
    assert READBACK.format("10:00 AM") in call.tts.said
    assert [b["slot_id"] for b in _booked(call)] == [SLOTS[0]["slot_id"]]
    assert CLAIMED not in _llm_text(call)  # the model never got the turn to claim it
    # The 409 routed to offer_slots, and the model there was told what happened.
    assert call.nodes()[-1] == "offer_slots"
    assert call.fm.state["offers"]["slots"].keys() == {s["slot_id"] for s in alternatives}
    assert "slot_unavailable" in str(call.fm.get_current_context())


def test_a_yes_that_books_goes_to_wrap_up_with_the_result() -> None:
    call = Call(SLOT_TAKEN_LIVE).run("I need an appointment.", "Tuesday at ten.", "Yes. Book it.")
    assert [b["slot_id"] for b in _booked(call)] == [SLOTS[0]["slot_id"]]
    assert call.nodes()[-1] == "wrap_up"
    assert check("You're booked for Tuesday at 10 AM.", call.flow.evidence).ok


@pytest.mark.parametrize(
    "reply",
    [
        "Is that the right one?",  # a question
        "Yes, and it's for my sore knee that keeps acting up.",  # longer: may carry a reason
        "Hmm, yes.",  # not a clear yes
    ],
)
def test_other_replies_to_the_read_back_are_left_to_the_llm(reply: str) -> None:
    call = Call(SLOT_TAKEN_LIVE).run("I need an appointment.", "Tuesday at ten.", reply)
    assert _booked(call) == []
    assert "confirm_booking" in [n for n, _ in call.llm.seen]


def test_a_failed_booking_with_no_route_stays_without_reading_back_again() -> None:
    gateway = FakeGateway(book_appointment=[(500, {"error": "internal", "message": "Boom."})])
    script = {**SLOT_TAKEN_LIVE, "confirm_booking": [("say", "Sorry, that didn't go through.")]}
    call = Call(script, gateway).run("I need an appointment.", "Tuesday at ten.", "Yes.")
    assert len(_booked(call)) == 1
    assert call.nodes()[-1] == "confirm_booking"
    assert call.tts.said.count(READBACK.format("10:00 AM")) == 1
    assert "Sorry, that didn't go through." in _llm_text(call)


# -- the visit reason goes with a booking made in code (D69) -----------------------------------

KNEE = "my knee keeps swelling"


def _noting(greet: dict[str, Any], book: dict[str, Any] | None = None) -> dict[str, list[Action]]:
    """SLOT_TAKEN_LIVE, with what the model gives when it takes the first two choices."""
    return {**SLOT_TAKEN_LIVE, "greet": [("call", "start_verification", greet)],
            "request": [("call", "book", book or {})]}  # fmt: skip


def test_a_reason_noted_at_the_start_is_booked_on_a_short_yes() -> None:
    script = _noting({"visit_reason": KNEE})
    call = Call(script).run("I need an appointment, my knee keeps swelling.", "Tuesday at ten.",
                            "Yes.")  # fmt: skip
    assert "confirm_booking" not in [n for n, _ in call.llm.seen]  # booked in code (D67)
    assert [(b["slot_id"], b.get("reason")) for b in _booked(call)] == [(SLOTS[0]["slot_id"], KNEE)]


def test_the_latest_reason_noted_is_the_one_booked() -> None:
    script = _noting({"visit_reason": "a checkup"}, {"visit_reason": KNEE})
    call = Call(script).run("I need a checkup.", "Tuesday at ten.", "Yeah.")
    assert [b.get("reason") for b in _booked(call)] == [KNEE]
    # A blank note doesn't wipe one already given.
    script = _noting({"visit_reason": KNEE}, {"visit_reason": "  "})
    call = Call(script).run("I need an appointment.", "Tuesday at ten.", "Yeah.")
    assert [b.get("reason") for b in _booked(call)] == [KNEE]


def test_without_a_reason_the_booking_has_none() -> None:
    call = Call(_noting({})).run("I need an appointment.", "Tuesday at ten.", "Yes.")
    assert [(b["slot_id"], "reason" in b) for b in _booked(call)] == [(SLOTS[0]["slot_id"], False)]


def test_the_models_own_reason_wins_over_the_noted_one() -> None:
    script = {**_noting({"visit_reason": "a checkup"}),
              "confirm_booking": [("call", "book_appointment", {"reason": KNEE})]}  # fmt: skip
    call = Call(script).run(
        "I need a checkup.",
        "Tuesday at ten.",
        "Yes, and it's really for my knee that keeps swelling.",
    )
    assert "confirm_booking" in [n for n, _ in call.llm.seen]  # the long yes went to the model
    assert [b.get("reason") for b in _booked(call)] == [KNEE]
    # When the model leaves it out, the noted one still goes with it.
    script = {**_noting({"visit_reason": KNEE}),
              "confirm_booking": [("call", "book_appointment", {})]}  # fmt: skip
    call = Call(script).run(
        "I need an appointment.", "Tuesday at ten.", "Yes please, that time is perfect for me."
    )
    assert [b.get("reason") for b in _booked(call)] == [KNEE]


def test_a_noted_reason_is_cut_to_what_the_booking_accepts() -> None:
    call = Call(_noting({"visit_reason": "x" * 500})).run("Hi.", "Tuesday at ten.", "Yes.")
    assert [len(b["reason"]) for b in _booked(call)] == [200]


def test_the_note_is_optional_for_the_model() -> None:
    call = Call(_noting({})).run("I need an appointment.")
    (start,) = CLINIC.flow.nodes["greet"].choices or []
    choice = call.flow._choice(start)
    assert choice.properties["visit_reason"]["maxLength"] == 200
    assert "visit_reason" not in choice.required


# -- a yes to the read-back books, as the caller says it (D77) ----------------------------------

NO_LLM_HERE = {**ENTITY_CORRECTION, "offer_slots": [("say", "Which day?")] * 3,
               # What gpt-oss did live when the yes reached it: chose the same time again.
               "confirm_booking": [("call", "choose_other_slot", {"slot_id": SLOTS[0]["slot_id"]})] * 3}  # fmt: skip


@pytest.mark.parametrize(
    "yes",
    [
        "Yes. Book it.",
        "Yes please, book it, thank you so much.",
        "Yes, that's perfect, please go ahead and book it for me.",
        "!then_said Yes. Book it.",  # the read-back committed after the reply, as live
    ],
)
def test_a_yes_to_the_read_back_books_in_code(yes: str) -> None:
    call = Call(NO_LLM_HERE).run("Book me in.", "Tuesday, please.", "Ten works.", yes)
    assert [b["slot_id"] for b in _booked(call)] == [SLOTS[0]["slot_id"]]
    assert call.tts.said.count(READBACK.format("10:00 AM")) == 1  # not read back again


def test_no_availability_live_shape_books_after_the_nearest_day() -> None:
    """Live 2026-12-09: Friday had nothing, Tuesday was offered, "Ten works." was read back,
    and "Yes. Book it." got the read-back again instead of a booking."""
    gateway = FakeGateway(search_open_slots=[(200, {"slots": []}), (200, {"slots": SLOTS})])
    call = Call(NO_LLM_HERE, gateway).run(
        "Book me in.", "Friday, please.", "Tuesday then.", "Ten works.", "!then_said Yes. Book it."
    )
    assert [b["slot_id"] for b in _booked(call)] == [SLOTS[0]["slot_id"]]


def test_interruption_live_shape_wait_no_without_commas_picks_the_afternoon() -> None:
    """Live 2026-12-09: speech-to-text wrote "Wait no the afternoon one." with no commas, and
    "no" was read as "not the afternoon"."""
    call = Call(NO_LLM_HERE).run(
        "Book me in.", "Tuesday at ten.", "Wait no the afternoon one.", "Yes. Two PM."
    )
    assert READBACK.format("2:00 PM") in call.tts.said
    assert [b["slot_id"] for b in _booked(call)] == [SLOTS[2]["slot_id"]]


@pytest.mark.parametrize(
    "reply",
    ["Yes, and it's for my knee.", "Yes? Is that with the doctor?", "Yes, but make it eleven."],
)
def test_a_yes_that_carries_more_is_left_to_the_llm(reply: str) -> None:
    assert not only_yes(reply)
