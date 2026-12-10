"""The two live booking failures of 2026-12-09, replayed (D77): each scenario passes, and fails
with its fix undone."""

import asyncio
import copy
import re
from typing import Any

import pytest

from evals.scenario import discover
from evals.scorers import score
from evals.sim import Record, run_scenario
from voice_runtime import readback
from voice_runtime.pipeline import ChoiceShortcut

SCENARIOS = {s.name: s for s in discover()}
LIVE = ["clinic/yes_after_readback", "clinic/interruption_unpunctuated"]


def _run(name: str) -> tuple[dict[str, Any], Record]:
    s = copy.deepcopy(SCENARIOS[name])
    r = asyncio.run(run_scenario(s))
    return {sc.name: sc.passed for sc in score(s, r)}, r


@pytest.mark.parametrize("name", LIVE)
def test_the_live_failure_now_books(name: str) -> None:
    scores, _ = _run(name)
    assert scores["task_success"] is True
    assert scores["first_reply"] is True


def test_with_the_old_shortcut_the_late_read_back_leaves_the_yes_to_the_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Before D77 the shortcut acted only when the caller's message was the context's last."""
    chose = ChoiceShortcut._chose

    async def old(self: ChoiceShortcut, frame: Any) -> bool:
        messages = [m for m in frame.context.get_messages() if isinstance(m, dict)]
        if messages and messages[-1].get("role") != "user":
            return False
        return await chose(self, frame)

    monkeypatch.setattr(ChoiceShortcut, "_chose", old)
    scores, r = _run("clinic/yes_after_readback")
    assert scores["task_success"] is False
    assert r.nodes.count("confirm_booking") >= 2  # the read-back said again, as live


def test_with_the_old_clause_split_wait_no_reads_as_not_the_afternoon(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(readback, "CLAUSE_END", re.compile(r"[.;!,]|\band\b|\bbut\b", re.I))
    scores, _ = _run("clinic/interruption_unpunctuated")
    assert scores["first_reply"] is False
