"""The booking path's rules (readback.py): read-backs from the gateway's data, a clear yes,
and the caller's spelling over what the LLM heard."""

from datetime import date
from pathlib import Path
from typing import Any

import pytest

from voice_runtime.config import DeploymentConfigError, load_deployment
from voice_runtime.flows import search_body
from voice_runtime.readback import (
    ReadbackError,
    confirmed,
    match_time,
    named_times,
    nearest_line,
    prefer_spelling,
    render,
    spelled_words,
)

ROOT = Path(__file__).parents[3]
SLOT = {"starts_at": "2030-03-05T15:30:00+00:00", "provider_name": "Dr. Adaeze Okafor"}


def test_render_fills_dates_and_times_in_the_clinics_zone() -> None:
    line = render("{slots.starts_at:date} at {slots.starts_at:time} with {slots.provider_name}.",
                  {"slots": SLOT}, "America/New_York")  # fmt: skip
    assert line == "Tuesday, March 5th at 10:30 AM with Dr. Adaeze Okafor."


@pytest.mark.parametrize(
    ("chosen", "message"),
    [({}, "nothing chosen from 'slots'"), ({"slots": {"starts_at": SLOT["starts_at"]}},
                                            "no 'provider_name'")],
)  # fmt: skip
def test_render_refuses_rather_than_say_a_gap(chosen: dict[str, Any], message: str) -> None:
    with pytest.raises(ReadbackError, match=message):
        render("{slots.starts_at:date} with {slots.provider_name}", chosen, "America/New_York")


@pytest.mark.parametrize(
    ("reply", "yes"),
    [
        ("Yes, that's right.", True), ("Yeah.", True), ("Correct.", True), ("Sure, book it.", True),
        ("That works.", True), ("Yes, eleven.", True), ("Okay, go ahead.", True),
        ("No.", False), ("No, that's all.", False), ("Not ten. Eleven is better.", False),
        ("Hmm, let me think.", False), ("Yes, but actually make it Wednesday.", False),
        ("Tuesday morning if you have it.", False), ("Wait.", False), ("", False),
    ],
)  # fmt: skip
def test_confirmed_needs_a_clear_yes(reply: str, yes: bool) -> None:
    assert confirmed(reply) is yes


def test_spelled_words_as_speech_to_text_writes_them() -> None:
    said = ["It's Jordan Tesswell, t e s t w e l l, born January second.", "J-O-R-D-A-N.",
            "T, E, S, T. I'm on line 2."]  # fmt: skip
    assert spelled_words(said) == ["testwell", "jordan", "test"]


@pytest.mark.parametrize(
    ("heard", "said", "name"),
    [
        ("Jordan Tesswell", ["Jordan Tesswell, t e s t w e l l."], "Jordan Testwell"),
        ("Jordan Testwell", ["no spelling here"], "Jordan Testwell"),
        ("Jordan Testwell", ["J O R D A N, T E S T W E L L"], "Jordan Testwell"),  # unchanged
        # The latest spelling wins: a correction replaces an earlier one.
        ("Maria Lopes", ["l o p e s", "sorry, l o p e z"], "Maria Lopez"),
        # A spelling unlike any heard word (a street, a code) leaves the name alone.
        ("Jordan Testwell", ["m a p l e"], "Jordan Testwell"),
    ],
)  # fmt: skip
def test_prefer_spelling(heard: str, said: list[str], name: str) -> None:
    assert prefer_spelling(heard, said) == name


def _with(tmp_path: Path, old: str, new: str) -> Path:
    src = ROOT / "deployments/clinic-demo"
    (tmp_path / "knowledge").symlink_to(src / "knowledge")
    text = (src / "deployment.yaml").read_text()
    assert old in text
    (tmp_path / "deployment.yaml").write_text(text.replace(old, new))
    return tmp_path / "deployment.yaml"


@pytest.mark.parametrize(
    ("old", "new", "problem"),
    [
        ("      confirm: [book_appointment]\n", "      confirm: [cancel_appointment]\n",
         r"confirm: 'cancel_appointment' is not one of this node's tools"),
        ("        Just to confirm: {slots.starts_at:date}", "        Just to confirm: {slot.starts_at:date}",
         r"readback: \{slot\.\.\.\} is not an offers list"),
        ("        Just to confirm: {slots.starts_at:date}", "        Just to confirm: {starts_at}",
         r"readback: placeholders are"),
    ],
)  # fmt: skip
def test_the_loader_checks_readback_and_confirm(
    tmp_path: Path, old: str, new: str, problem: str
) -> None:
    with pytest.raises(DeploymentConfigError, match=problem):
        load_deployment(_with(tmp_path, old, new))


def test_confirm_needs_a_readback(tmp_path: Path) -> None:
    text = (ROOT / "deployments/clinic-demo/deployment.yaml").read_text()
    start = text.index("      readback: >-\n        Just to confirm: {slots")
    end = text.index("      confirm: [book_appointment]")
    with pytest.raises(DeploymentConfigError, match=r"confirm: needs a readback"):
        load_deployment(_with(tmp_path, text[start:end], ""))


# -- the caller naming one of the offered times (D60) ------------------------------------------

TZ = "America/New_York"
OFFERED = {  # Tuesday 10, 11 and 2 PM, and Wednesday 10, in the clinic's zone
    "tue10": {"starts_at": "2030-03-05T10:00:00-05:00"},
    "tue11": {"starts_at": "2030-03-05T11:00:00-05:00"},
    "tue14": {"starts_at": "2030-03-05T14:00:00-05:00"},
    "wed10": {"starts_at": "2030-03-06T10:00:00-05:00"},
}
TUESDAY = {k: v for k, v in OFFERED.items() if k.startswith("tue")}


@pytest.mark.parametrize(
    ("said", "times"),
    [
        ("The ten o'clock works.", [(10, 0, None)]),
        ("I\u2019ll take the 2 o\u2019clock", [(2, 0, None)]),
        ("Two PM.", [(2, 0, "pm")]),
        ("10:30 in the morning", [(10, 30, "am")]),
        ("Eleven thirty", [(11, 30, None)]),
        ("Not ten. Eleven is better.", [(11, 0, None)]),  # "not ten" is left out
        ("born January second nineteen eighty", []),  # not "nine", "eight"
        ("Wait. No. The afternoon one.", []),  # "one" as a pronoun
        ("at one please", [(1, 0, None)]),
        ("March 5th", []),  # a date, not a time
        ("noon", [(12, 0, "pm")]),
    ],
)
def test_named_times_are_the_times_a_caller_means(said: str, times: list[Any]) -> None:
    assert named_times(said) == times


@pytest.mark.parametrize(
    ("said", "items", "chosen"),
    [
        ("The ten o'clock works.", TUESDAY, "tue10"),
        ("Not ten. Eleven is better.", TUESDAY, "tue11"),
        ("Yes. Two PM.", TUESDAY, "tue14"),
        ("2 o'clock", TUESDAY, "tue14"),  # no AM or PM: the offered one
        ("11 PM", TUESDAY, None),  # not the 11 AM slot
        ("10 AM", TUESDAY, "tue10"),
        ("Tuesday at ten.", OFFERED, "tue10"),  # the weekday settles it
        ("Ten, please.", OFFERED, None),  # Tuesday or Wednesday: ambiguous
        ("Thursday at ten.", OFFERED, None),
        ("Ten or eleven, either.", TUESDAY, None),
        ("Is ten the earliest?", TUESDAY, None),  # a question
        ("Do you have anything at ten", TUESDAY, None),  # still looking
        ("Something later, maybe eleven", TUESDAY, None),
        ("Eleven thirty", TUESDAY, None),  # not offered
        ("Tuesday morning if you have it.", TUESDAY, None),  # no time named
    ],
)
def test_a_reply_chooses_only_when_exactly_one_offer_fits(
    said: str, items: dict[str, Any], chosen: str | None
) -> None:
    assert match_time(said, items, "starts_at", TZ) == chosen


def test_by_time_needs_exactly_one_pick(tmp_path: Path) -> None:
    old = "          to: confirm_booking\n          pick: { slot_id: slots }"
    new = "          to: confirm_booking"
    with pytest.raises(DeploymentConfigError, match="by_time: needs exactly one pick"):
        load_deployment(_with(tmp_path, old, new))


NOTED = "      noted: { book_appointment: { reason: visit_reason } }"


@pytest.mark.parametrize(
    ("new", "problem"),
    [
        ("      noted: { book_appointment: { slot_id: visit_reason } }", "only optional fields"),
        ("      noted: { book_appointment: { reason: why } }", "no choice notes 'why'"),
        ("      noted: { book_appointment: { purpose: visit_reason } }", "has no field 'purpose'"),
        ("      noted: { cancel_appointment: { reason: visit_reason } }", "not one of this node"),
    ],
)
def test_noted_fields_are_checked(tmp_path: Path, new: str, problem: str) -> None:
    with pytest.raises(DeploymentConfigError, match=problem):
        load_deployment(_with(tmp_path, NOTED, new))


def test_a_note_cannot_reuse_a_pick_argument(tmp_path: Path) -> None:
    old = "          pick: { slot_id: slots }\n          # A reply naming"
    new = ("          pick: { slot_id: slots }\n          notes: { slot_id: The slot as heard. }\n"
           "          # A reply naming")  # fmt: skip
    with pytest.raises(DeploymentConfigError, match=r"notes\.slot_id: already a pick"):
        load_deployment(_with(tmp_path, old, new))


# -- the nearest days with openings (D74) -----------------------------------------------------

ARGS = "args: { date_from: day_from, date_to: day_to, part_of_day: part_of_day }"


@pytest.mark.parametrize(
    ("new", "problem"),
    [
        ("args: { date_from: day, part_of_day: part_of_day }",
         r"nearest_days: needs day_from and day_to in args"),
        ("args: { date_from: day_from, part_of_day: part_of_day }",
         r"day_from and day_to go together"),
        ("args: { part_of_day: part_of_day }", r"one field must take the day"),
    ],
)  # fmt: skip
def test_the_loader_checks_day_search_args(tmp_path: Path, new: str, problem: str) -> None:
    with pytest.raises(DeploymentConfigError, match=problem):
        load_deployment(_with(tmp_path, ARGS, new))


def test_search_body_maps_the_range_to_the_tools_fields() -> None:
    args = {"date_from": "day_from", "date_to": "day_to", "part_of_day": "part_of_day"}
    monday, friday = date(2030, 3, 4), date(2030, 3, 8)
    assert search_body(args, monday, friday, None) == {
        "date_from": "2030-03-04", "date_to": "2030-03-08"}  # fmt: skip
    assert search_body({"on": "day", "part_of_day": "part_of_day"}, friday, friday, "morning") == {
        "on": "2030-03-08", "part_of_day": "morning"}  # fmt: skip


def test_the_nearest_line_names_the_day_asked_and_the_days_found() -> None:
    friday = date(2030, 3, 8)
    assert nearest_line(friday, "morning", [date(2030, 3, 5), date(2030, 3, 11)]) == (
        "There's nothing open on Friday, March 8th in the morning. The nearest days with "
        "openings are Tuesday, March 5th and Monday, March 11th. Would one of those work?"
    )
    assert nearest_line(friday, None, [date(2030, 3, 7)]) == (
        "There's nothing open on Friday, March 8th. The nearest day with openings is "
        "Thursday, March 7th. Would that work?"
    )


# -- optional fields may be null (D77) -------------------------------------------------------


def test_optional_llm_fields_accept_null_and_required_ones_do_not() -> None:
    from voice_runtime.tools import llm_parameters

    _, props, required = llm_parameters("search_open_slots")
    for name, schema in props.items():
        if name in required:
            assert "null" not in schema.get("type", [])
        elif "type" in schema:
            assert "null" in schema["type"]
            assert "enum" not in schema or None in schema["enum"]


def test_a_null_visit_reason_is_a_valid_start_verification_call() -> None:
    import jsonschema
    from test_flows import CLINIC, FakeGateway  # noqa: F401  (the clinic's real flow)

    from voice_runtime.flows import ConfigFlow
    from voice_runtime.gateway import GatewayClient, GatewaySettings

    flow = ConfigFlow(CLINIC, GatewayClient(GatewaySettings("http://x", "t" * 32), "c"))
    (choice,) = [c for c in CLINIC.flow.nodes["greet"].choices or []
                 if c.name == "start_verification"]  # fmt: skip
    schema = flow._choice(choice)
    params = {"type": "object", "properties": schema.properties, "required": schema.required}
    jsonschema.validate({"visit_reason": None}, params)  # what gpt-oss sent, refused by Groq
    jsonschema.validate({}, params)
