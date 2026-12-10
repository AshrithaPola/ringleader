"""Tonight's live re-run (make live-tonight): several scenarios at once, a token cap, and the
guardrail events printed at the end. No provider is called here."""

import json
import re
from pathlib import Path

import pytest

from evals import cost
from evals.events import log_report, report
from evals.events import main as events_main
from evals.run import main, over_budget
from evals.scenario import discover

ROOT = Path(__file__).parents[3]
TONIGHT = ["clinic/slot_taken", "clinic/interruption", "clinic/no_availability"]


def test_several_scenarios_run_from_one_comma_separated_list(tmp_path: Path) -> None:
    out = tmp_path / "fake.json"
    assert main(["--scenario", ",".join(TONIGHT) + ",clinic/slot_taken", "--json", str(out)]) == 0
    assert [r["scenario"] for r in json.loads(out.read_text())] == TONIGHT  # in order, no repeat


def test_an_unknown_scenario_is_an_error() -> None:
    assert main(["--scenario", "clinic/no_such_thing"]) == 2


def test_the_token_cap_counts_the_next_calls_estimate() -> None:
    (s,) = discover("clinic/slot_taken")
    est = cost.estimate(s)
    need = est.llm_input_tokens + est.llm_output_tokens
    assert not over_budget(0, s, None)  # no cap
    assert not over_budget(0, s, need)  # exactly fits
    assert over_budget(1, s, need)
    assert over_budget(50_000, s, 70_000) is (50_000 + need > 70_000)


def test_the_default_cap_fits_tonights_calls_inside_the_free_day() -> None:
    target = (ROOT / "Makefile").read_text()
    cap = int(re.search(r"--max-tokens \$\(or \$\(MAX_TOKENS\),(\d+)\)", target).group(1))  # type: ignore[union-attr]
    planned = sum(
        e.llm_input_tokens + e.llm_output_tokens
        for e in (cost.estimate(s) for name in TONIGHT for s in discover(name))
    )
    # All can start, and even at Groq's higher count (about 1.5x) stay under its 200k a day.
    assert planned <= cap <= 100_000 and planned * 1.5 < 200_000


def test_the_make_target_stops_talk_runs_them_and_prints_the_events() -> None:
    text = (ROOT / "Makefile").read_text()
    recipe = text.split("\nlive-tonight:", 1)[1].split("\n\n", 1)[0]
    assert "LIVE_TONIGHT := " + ",".join(TONIGHT) in text
    # "[v]" keeps pkill from matching the recipe's own shell, which holds the pattern.
    assert 'pkill -f "[v]oice_runtime.server --browser"' in recipe
    assert recipe.index("pkill") < recipe.index("--mode live --scenario")
    assert "--dry-run" in recipe and "--json live-tonight.json" in recipe
    assert "evals.events live-tonight.json --kinds reasoning_leak,repeated_question" in recipe
    assert "rm -f live-tonight.json" in recipe  # never last night's events
    assert "exit $$status" in recipe  # the run's own exit code, after the events print


ROWS = [
    {"scenario": "clinic/slot_taken", "guardrail": [
        {"turn": 3, "kind": "reasoning_leak", "reason": "reasoning_stripped",
         "source": {"parts": ["note"], "sentences": 1, "words": 2, "after_spoken": True}},
        {"turn": 5, "kind": "action", "reason": "no_tool_result", "source": {}},
    ]},
    {"scenario": "clinic/interruption", "guardrail": []},
]  # fmt: skip


def test_events_are_listed_with_a_count_per_kind_asked_for() -> None:
    text = report(ROWS, ["reasoning_leak", "repeated_question"])
    assert "clinic/slot_taken turn 3: reasoning_leak (reasoning_stripped)" in text
    assert "action" not in text
    assert text.splitlines()[-2:] == ["  reasoning_leak: 1", "  repeated_question: 0"]


def test_without_kinds_every_event_is_listed() -> None:
    assert "  action: 1" in report(ROWS)
    assert report([]).splitlines()[-1] == "  none"


def test_a_missing_file_says_the_run_stopped(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert events_main([str(tmp_path / "nope.json")]) == 2
    assert "not written" in capsys.readouterr().err


def test_an_exact_scenario_name_runs_only_that_scenario() -> None:
    """clinic/interruption must not also pick up clinic/interruption_unpunctuated (D77)."""
    assert [s.name for s in discover("clinic/interruption")] == ["clinic/interruption"]
    assert "clinic/interruption_unpunctuated" in [s.name for s in discover("interruption")]


def test_the_runtime_log_lines_are_in_the_json_and_reported(tmp_path: Path) -> None:
    out = tmp_path / "fake.json"
    assert main(["--scenario", "clinic/yes_after_readback", "--json", str(out)]) == 0
    rows = json.loads(out.read_text())
    assert any(line.get("msg") == "confirmed from the caller's yes" for line in rows[0]["logs"])
    text = log_report(rows, ["confirmed from", "read-back reply"])
    assert "clinic/yes_after_readback" in text and "tool=book_appointment" in text
    assert log_report([{"scenario": "x", "logs": []}], ["anything"]).endswith("none")
    recipe = (ROOT / "Makefile").read_text().split("\nlive-tonight:", 1)[1].split("\n\n", 1)[0]
    assert '--logs "read-back reply,confirmed from' in recipe
