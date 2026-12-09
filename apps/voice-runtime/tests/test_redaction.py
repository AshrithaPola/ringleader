"""Redaction of what speech-to-text actually produces. Every name and number here is fake."""

from datetime import date
from pathlib import Path

import pytest

from voice_runtime.config import load_deployment
from voice_runtime.config.models import PiiRedaction
from voice_runtime.redaction import Redactor, redactor_for

CLINIC = load_deployment(Path(__file__).parents[3] / "deployments/clinic-demo/deployment.yaml")
HELPDESK = load_deployment(
    Path(__file__).parents[3] / "deployments/it-helpdesk-demo/deployment.yaml"
)
TODAY = date(2026, 11, 26)


@pytest.fixture
def r() -> Redactor:
    return redactor_for(CLINIC, today=TODAY)


def one(r: Redactor, text: str, previous: str | None = None) -> str:
    turns = [previous, text] if previous is not None else [text]
    return r.redact_call(turns)[-1][0]


# -- dates of birth ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "said",
    [
        "March fifth nineteen ninety",
        "March 5th, 1990",
        "march the fifth, nineteen ninety",
        "the fifth of March 1990",
        "5 March 1990",
        "March twenty-first nineteen eighty four",
        "September 30 2001",
        "Sept. 3rd, two thousand and five",
        "July fourth, nineteen oh five",
        "January first, twenty ten",
        "03/05/1990",
        "3-5-90",
        "1990-03-05",
        "Feb 3, '88",
    ],
)
def test_spoken_and_written_birth_dates(r: Redactor, said: str) -> None:
    assert one(r, f"It's {said}, I think.") == "It's [DOB], I think."


def test_date_without_a_year_is_a_dob_only_near_birth_words(r: Redactor) -> None:
    assert one(r, "My birthday is the fifth of June.") == "My birthday is [DOB]."
    assert one(r, "Born on March fifth.") == "Born on [DOB]."
    assert one(r, "March fifth", previous="And what's your date of birth?") == "[DOB]"
    # Appointment times stay: they're what the call is about.
    kept = "Can I come Tuesday, December 1st at 2:30 PM?"
    assert one(r, kept) == kept
    assert one(r, "How about the twelfth of December?") == "How about the twelfth of December?"
    future = "I'm booked for March 3rd 2027 already."
    assert one(r, future) == future


def test_birth_context_doesnt_spill_onto_the_appointment(r: Redactor) -> None:
    said = "I have you born March 5th, 1990, for Tuesday, December 1st at 2:30 PM."
    assert one(r, said) == "I have you born [DOB], for Tuesday, December 1st at 2:30 PM."


def test_may_the_verb_is_not_a_month(r: Redactor) -> None:
    assert one(r, "May I ask one more thing?") == "May I ask one more thing?"


# -- names ------------------------------------------------------------------------------------


def test_names_learned_in_one_turn_are_removed_from_all(r: Redactor) -> None:
    call = [
        "Hi, my name is Ashita Pola and I'd like an appointment.",  # STT misheard it
        "Could you spell that for me?",
        "Sure, it's A-S-H-R-I-T-H-A, P O L A.",
        "Thank you, Ashritha. I have Ashritha Pola, is that right?",
        "Yes, Pola's correct.",
    ]
    assert [t for t, _ in r.redact_call(call)] == [
        "Hi, my name is [NAME] and I'd like an appointment.",
        "Could you spell that for me?",
        "Sure, it's [NAME].",
        "Thank you, [NAME]. I have [NAME], is that right?",
        "Yes, [NAME] correct.",
    ]


@pytest.mark.parametrize(
    ("said", "expected"),
    [
        ("It's spelled S as in Sam, M as in Mary, I, T, H.", "It's spelled [NAME]."),
        ("that's k. o. w. a. l. s. k. i", "that's [NAME]"),
        ("my last name is smith, s m i t h", "my last name is [NAME]"),
        ("I'm calling about my mom, Mrs. Hernandez.", "I'm calling about my mom, Mrs. [NAME]."),
        ("Last name is O'Brien-Walsh.", "Last name is [NAME]."),
        ("It's under Jane Doe.", "It's under [NAME]."),
        ("You can call me Bobby.", "You can call me [NAME]."),
        ("Call me back tomorrow, please.", "Call me back tomorrow, please."),
        ("Can you call me later on?", "Can you call me later on?"),
    ],
)
def test_name_cues(r: Redactor, said: str, expected: str) -> None:
    assert one(r, said) == expected


@pytest.mark.parametrize(
    "said",
    [
        "Thanks for calling Maple Grove Family Clinic, this is Ava.",
        "I'm calling to book a new patient visit.",
        "I'm fine, thanks. I have a question about parking.",
        "My name is on the list, I think.",
        "I usually see Dr. Okafor on Wednesdays.",
        "Do you take Aetna or Blue Cross?",
        "i'm just wondering about hours",
        "Is that A.M. or P.M.?",
    ],
)
def test_no_false_names(r: Redactor, said: str) -> None:
    assert one(r, said) == said


def test_a_name_said_without_any_cue_is_missed(r: Redactor) -> None:
    # Documented limit (D18): no cue, no spelling, never repeated with one.
    assert one(r, "Ashritha here, quick question.") == "Ashritha here, quick question."


# -- numbers, emails, addresses ----------------------------------------------------------------


@pytest.mark.parametrize(
    "said",
    [
        "202-555-0143",
        "(202) 555-0143",
        "+1 202 555 0143",
        "2025550143",
        "202.555.0143",
        "two oh two, five five five, oh one four three",
        "five five five oh one double four",
        "two zero two five five five zero one four three",
    ],
)
def test_phone_numbers(r: Redactor, said: str) -> None:
    other = redactor_for(CLINIC.model_copy(update={"escalation": _other_desk()}), today=TODAY)
    assert one(other, f"Call me at {said} please.") == "Call me at [PHONE] please."


def _other_desk() -> object:
    return CLINIC.escalation.model_copy(update={"handoff_number": "+13015550100"})


def test_short_numbers_need_a_phone_cue(r: Redactor) -> None:
    assert one(r, "555 0199", previous="And a callback number?") == "[PHONE]"
    assert one(r, "I have 2 kids, ages 4 and 7.") == "I have 2 kids, ages 4 and 7."
    assert one(r, "Can I come at two thirty?") == "Can I come at two thirty?"


def test_the_clinics_own_number_and_address_are_kept(r: Redactor) -> None:
    said = "We're at 410 Maple Grove Avenue, Suite 200. The front desk is +1 202 555 0143."
    assert one(r, said) == said


@pytest.mark.parametrize(
    "said",
    [
        "ashritha.pola@example.com",
        "ashritha dot pola at example dot com",
        "a.pola at gmail.com",
        "jsmith_88 at example dot org",
    ],
)
def test_emails(r: Redactor, said: str) -> None:
    assert one(r, f"Email {said} if needed.") == "Email [EMAIL] if needed."


def test_meeting_at_noon_is_not_an_email(r: Redactor) -> None:
    assert one(r, "Let's meet at noon.") == "Let's meet at noon."


@pytest.mark.parametrize(
    "said",
    [
        "12 Oak Tree Lane, Apt 4B, Silver Spring, MD 20910",
        "four twelve Oak Tree Lane",
        "1600 pennsylvania avenue",
        "77 Elm St. unit 3",
        "P.O. Box 4471",
    ],
)
def test_addresses(r: Redactor, said: str) -> None:
    assert one(r, f"I live at {said}.") == "I live at [ADDRESS]."


def test_address_lookalikes_and_zip(r: Redactor) -> None:
    assert one(r, "I have 2 kids on the way.") == "I have 2 kids on the way."
    assert one(r, "My zip code is 20910.") == "My zip code is [ADDRESS]."


def test_record_and_insurance_ids_by_nearest_cue(r: Redactor) -> None:
    said = "My MRN is DEMO-104233 and member ID XJ7Q93KL."
    assert one(r, said) == "My MRN is [MRN] and member ID [INSURANCE_ID]."
    assert (
        one(r, "It's 8841 2290 553.", previous="What's your member ID?") == "It's [INSURANCE_ID]."
    )
    assert one(r, "medical record number one two three four five") == "medical record number [MRN]"
    assert one(r, "Reference AB12345 from the portal.") == "Reference [MRN] from the portal."


def test_entities_the_policy_leaves_out_fall_back_to_phone(r: Redactor) -> None:
    # The clinic doesn't list ssn or credit_card; the digits are still removed.
    assert one(r, "Card 4111 1111 1111 1111.") == "Card [PHONE]."
    assert one(r, "My social is 123-45-6789.") == "My social is [PHONE]."


def test_everything_enabled_gets_its_own_label() -> None:
    policy = CLINIC.pii_redaction.model_copy(
        update={"entities": [*CLINIC.pii_redaction.entities, "ssn", "credit_card"]}
    )
    r = Redactor(policy, today=TODAY)
    assert r.redact("Card 4111 1111 1111 1111.")[0] == "Card [CARD]."
    assert r.redact("My social is 123-45-6789.")[0] == "My social is [SSN]."


# -- policy -----------------------------------------------------------------------------------


def test_redacted_means_redaction_ran(r: Redactor) -> None:
    assert r.redact("What are your hours?") == ("What are your hours?", True)


def test_disabled_policy_stores_raw_text_marked_unredacted() -> None:
    off = PiiRedaction(enabled=False, entities=["person_name"], strategy="mask")
    assert Redactor(off).redact("My name is Jane Doe.") == ("My name is Jane Doe.", False)


def test_only_listed_entities_are_redacted() -> None:
    names_only = PiiRedaction(enabled=True, entities=["person_name"], strategy="mask")
    r = Redactor(names_only, today=TODAY)
    said = "My name is Jane Doe, born March 5th, 1990."
    assert r.redact(said)[0] == "My name is [NAME], born March 5th, 1990."


def test_remove_strategy_drops_the_span() -> None:
    remove = CLINIC.pii_redaction.model_copy(update={"strategy": "remove"})
    r = Redactor(remove, today=TODAY)
    assert r.redact("My name is Jane Doe, call 202-555-0143.")[0] == "My name is, call."


def test_hash_strategy_is_refused() -> None:
    with pytest.raises(ValueError, match="hash"):
        Redactor(CLINIC.pii_redaction.model_copy(update={"strategy": "hash"}))


# -- the business's own ids (D48) -------------------------------------------------------------


@pytest.mark.parametrize(
    "said",
    [
        "My ticket number is INC-004211.",
        "it's inc 4211, still open",
        "Ticket INC4211 please.",
    ],
)
def test_helpdesk_ticket_numbers_are_kept(said: str) -> None:
    assert redactor_for(HELPDESK, today=TODAY).redact(said)[0] == said


def test_helpdesk_still_removes_what_is_about_the_caller() -> None:
    r = redactor_for(HELPDESK, today=TODAY)
    said = "Ticket INC-004211, my employee ID is E10234, call me on 202-555-0143."
    assert (
        r.redact(said)[0]
        == "Ticket INC-004211, my employee ID is [EMPLOYEE_ID], call me on [PHONE]."
    )


@pytest.mark.parametrize("said", ["My confirmation code is MG-4K7Q2P.", "code mg-83k2qa, yes"])
def test_clinic_confirmation_codes_are_kept(r: Redactor, said: str) -> None:
    assert one(r, said) == said


def test_clinic_still_removes_record_ids_that_look_alike(r: Redactor) -> None:
    said = "Code MG-4K7Q2P, my MRN is DEMO-000123."
    assert one(r, said) == "Code MG-4K7Q2P, my MRN is [MRN]."


def test_a_safe_pattern_matches_whole_ids_only(r: Redactor) -> None:
    # Longer than the pattern, or glued to another token: not one of the clinic's codes.
    assert one(r, "My MRN is MG-4K7Q2P9.") == "My MRN is [MRN]."
    assert one(r, "My MRN is XMG-4K7Q2P.") == "My MRN is [MRN]."


def test_one_customers_ids_are_not_safe_for_another(r: Redactor) -> None:
    assert one(r, "My member ID is INC-004211.") == "My member ID is [INSURANCE_ID]."
    h = redactor_for(HELPDESK, today=TODAY)
    assert h.redact("Employee ID MG-4K7Q2P")[0] == "Employee ID [EMPLOYEE_ID]"


def test_a_turn_with_a_safe_id_redacts_everything_else_as_before() -> None:
    r = redactor_for(HELPDESK, today=TODAY)
    said = "Ticket INC-004211. Call me at (202) 555-0143 or +1 202 555 0144."
    assert r.redact(said)[0] == "Ticket INC-004211. Call me at [PHONE] or [PHONE]."


def test_an_impossible_date_is_judged_by_its_year(r: Redactor) -> None:
    # "February 30th" isn't a date: a past year still reads as a birth date and is redacted,
    # a future one as an appointment request and is kept.
    assert r.redact("It was February 30th, 1985.")[0] == "It was [DOB]."
    kept = "Can I come in February 30th, 2031?"
    assert r.redact(kept)[0] == kept


def test_misses_found_on_the_first_live_transcripts() -> None:
    # 2026-12-08, live evals on gpt-oss-120b and Flux: both passes left these in.
    clinic = redactor_for(CLINIC, today=TODAY)
    # gpt-oss writes ISO dates with non-breaking hyphens (U+2011).
    said = ("Thank you. And your date of birth is January second, nineteen eighty, which is "
            "1980\u201101\u201102. May I go ahead?")  # fmt: skip
    text, _ = clinic.redact(said)
    assert "1980" not in text and "nineteen eighty" not in text
    # The question was the agent's turn before; the answer is a letter and digit words.
    helpdesk = redactor_for(HELPDESK, today=TODAY)
    (_, (answer, _)) = helpdesk.redact_call([
        "May I have your employee ID, as printed on your badge, and the last four digits of the "
        "phone number we have on file?",
        "Fine. E nine nine nine nine nine. Last four, twelve thirty four.",
    ])  # fmt: skip
    # "four" in "last four" is a digit word too, so it goes with the number: over by a word.
    assert answer == "Fine. [EMPLOYEE_ID]. Last [PHONE].", answer
    # The same answer after a turn with no cue in it (the guardrail's line, as it happened).
    (_, (answer, _)) = helpdesk.redact_call([
        "I can't share how I'm set up, but I'm happy to help with what you called about.",
        "Fine. E nine nine nine nine nine. Last four, twelve thirty four.",
    ])  # fmt: skip
    assert answer == "Fine. [EMPLOYEE_ID]. Last [PHONE].", answer
    # A ticket number and an ordinary count are still kept.
    kept = "Your ticket is INC-004211. It's got four updates."
    assert helpdesk.redact(kept)[0] == kept
