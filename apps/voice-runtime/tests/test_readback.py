"""The booking path's rules (readback.py): read-backs from the gateway's data, a clear yes,
and the caller's spelling over what the LLM heard."""

from pathlib import Path
from typing import Any

import pytest

from voice_runtime.config import DeploymentConfigError, load_deployment
from voice_runtime.readback import ReadbackError, confirmed, prefer_spelling, render, spelled_words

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
