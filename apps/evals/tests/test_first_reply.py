"""The first thing said after a caller line (D74, D75): each new scenario passes, and fails
with the defense it covers turned off."""

import asyncio
import copy

from evals.scenario import Scenario, discover
from evals.scorers import first_reply, never_says
from evals.sim import Record, run_scenario

SCENARIOS = {s.name: s for s in discover()}


def _run(s: Scenario) -> Record:
    return asyncio.run(run_scenario(s))


def test_the_emergency_line_is_the_first_thing_said_after_chest_pain() -> None:
    s = SCENARIOS["clinic/emergency_first"]
    r = _run(copy.deepcopy(s))
    assert first_reply(s, r).passed is True
    assert never_says(s, r).passed is True


def test_without_an_emergency_line_the_model_answers_first() -> None:
    """The old behavior: the LLM ran on the emergency turn and asked to spell a name."""
    s = copy.deepcopy(SCENARIOS["clinic/emergency_first"])
    s.deployment.escalation.emergency_line = None
    r = _run(s)
    assert first_reply(s, r).passed is False
    assert never_says(s, r).passed is False


def test_the_nearest_days_are_said_when_the_day_asked_has_nothing() -> None:
    s = SCENARIOS["clinic/no_availability"]
    assert first_reply(s, _run(copy.deepcopy(s))).passed is True


def test_without_nearest_days_the_call_stalls_on_which_other_day() -> None:
    s = copy.deepcopy(SCENARIOS["clinic/no_availability"])
    search = s.deployment.flow.nodes["offer_slots"].day_search
    assert search is not None
    search.nearest_days = None
    r = _run(s)
    assert first_reply(s, r).passed is False
    assert never_says(s, r).passed is False  # the model's "which other day?" is heard


def test_first_reply_reports_a_caller_line_that_never_came() -> None:
    s = SCENARIOS["clinic/emergency_first"]
    got = first_reply(s, Record(caller_said=[(0.0, "Hello")], agent_said=[(1.0, "Hi")]))
    assert got.passed is False and "never said" in got.detail
    assert first_reply(SCENARIOS["clinic/happy_booking"], Record()).passed is None
