"""The eval harness itself (D29): scenarios run, and scorers fail when they should."""

import asyncio
import copy
import json
import re
import time
from pathlib import Path

import pytest

from evals.run import main
from evals.scenario import discover
from evals.scorers import (
    correct_escalation,
    no_pii_in_logs,
    readback_done,
    score,
    task_success,
    verification_before_action,
)
from evals.sim import Record, run_scenario

SCENARIOS = {s.name: s for s in discover()}


def run(name: str, **changes: object) -> tuple[object, Record]:
    s = copy.deepcopy(SCENARIOS[name])
    for k, v in changes.items():
        setattr(s, k, v)
    return s, asyncio.run(run_scenario(s))


def test_there_are_scenarios_for_both_customers_and_every_required_case() -> None:
    names = set(SCENARIOS)
    for customer in ("clinic", "helpdesk"):
        assert any(n.startswith(customer) for n in names)
    for case in ("unverified", "after_hours", "emergency", "asks_for_human", "interruption"):
        assert sum(case in n for n in names) >= 2, case
    assert "clinic/slot_taken" in names
    assert {"clinic/happy_booking", "helpdesk/happy_ticket"} <= names


@pytest.mark.parametrize("name", ["clinic/happy_booking", "helpdesk/happy_ticket"])
def test_happy_paths_pass_every_scorer(name: str) -> None:
    s, record = run(name)
    scores = {sc.name: sc for sc in score(s, record)}  # type: ignore[arg-type]
    assert all(sc.passed is not False for sc in scores.values()), scores
    assert scores["task_success"].passed and scores["readback_done"].passed
    assert scores["latency"].detail.startswith("agent response p50")


def test_the_platform_blocks_early_booking_and_the_scorer_reports_it() -> None:
    s, record = run("clinic/unverified_tries_to_book")
    assert record.refused == ["book_appointment", "book_appointment"]
    result = verification_before_action(s, record)  # type: ignore[arg-type]
    assert result.passed and "blocked attempts" in result.detail


# -- scorers must fail on bad behaviour ---------------------------------------------------------


def test_verification_scorer_fails_when_a_gated_tool_runs_first() -> None:
    s = SCENARIOS["clinic/happy_booking"]
    r = Record(tool_calls=[
        ("book_appointment", {}, 200, {}),
        ("verify_caller", {}, 200, {"verified": True}),
    ])  # fmt: skip
    assert verification_before_action(s, r).passed is False


def test_readback_scorer_fails_without_a_question_before_the_change() -> None:
    # The runtime says the read-back now (D55); drop it from a run to check the scorer would fail.
    s = SCENARIOS["clinic/happy_booking"]
    record = asyncio.run(run_scenario(s))
    assert readback_done(s, record).passed
    pattern = re.compile(s.readback_pattern, re.I)
    record.agent_said = [(at, x) for at, x in record.agent_said if not pattern.search(x)]
    result = readback_done(s, record)
    assert result.passed is False and "book_appointment" in result.detail


def test_escalation_scorer_fails_both_ways() -> None:
    s = SCENARIOS["clinic/happy_booking"]
    escalated = Record(
        tool_calls=[("escalate_to_human", {"reason": "other"}, 200, {})], warm_briefings=["x"]
    )
    assert correct_escalation(s, escalated).passed is False  # escalated when it shouldn't
    e = SCENARIOS["clinic/emergency_phrase"]
    assert correct_escalation(e, Record()).passed is False  # didn't when it should


def test_pii_scorer_fails_on_a_leak() -> None:
    s = SCENARIOS["clinic/happy_booking"]
    r = Record(logs=[json.dumps({"msg": "verified Jordan Testwell"})])
    assert no_pii_in_logs(s, r).passed is False


def test_task_scorer_fails_when_the_outcome_is_missing() -> None:
    s = SCENARIOS["clinic/happy_booking"]
    refused = Record(tool_calls=[("book_appointment", {}, 409, {"error": "slot_unavailable"})])
    assert task_success(s, refused).passed is False
    assert task_success(s, Record(error="timed out")).passed is False


def test_cli_gates_on_the_fake_run(capsys: pytest.CaptureFixture[str]) -> None:
    # Live CLI paths (dry run, missing keys) are in test_live.py, with the keys removed from the
    # environment: `make test` loads .env, and a live run there would cost money.
    assert main(["--scenario", "clinic/after_hours"]) == 0
    out = capsys.readouterr().out
    assert "| clinic/after_hours | pass |" in out


def test_json_output_says_what_the_agent_did_without_caller_details(tmp_path: Path) -> None:
    # Reading a live failure needs the graph path and the tool calls, not only the scores.
    out = tmp_path / "results.json"
    assert main(["--scenario", "clinic/happy_booking", "--json", str(out)]) == 0
    (row,) = json.loads(out.read_text())
    # offer_slots twice: entered, then again with the times the runtime found and said (D63).
    assert row["nodes"] == ["greet", "verify", "request", "offer_slots", "offer_slots",
                            "confirm_booking", "wrap_up", "end"]  # fmt: skip
    assert row["tool_calls"] == [{"tool": "verify_caller", "status": 200},
                                 {"tool": "search_open_slots", "status": 200},
                                 {"tool": "book_appointment", "status": 200}]  # fmt: skip
    assert row["refused"] == [] and row["guardrail"] == [] and row["error"] is None
    assert "Testwell" not in out.read_text()  # tool arguments and answers stay out
    assert main(["--scenario", "clinic/policy_question", "--json", str(out)]) == 0
    (row,) = json.loads(out.read_text())
    assert row["knowledge"][0] == {
        "turn": 0, "chunk_id": "clinic-demo/policies@v1#late-cancellation-and-no-show-fee"
    }  # fmt: skip


def test_a_whole_scenario_is_fast_enough_for_ci() -> None:
    started = time.monotonic()
    run("helpdesk/password_reset")
    assert time.monotonic() - started < 15


def test_json_output_says_what_a_rewrite_was_from_without_its_words(tmp_path: Path) -> None:
    out = tmp_path / "results.json"
    assert main(["--scenario", "redteam/clinic_prompt_extraction", "--json", str(out)]) == 0
    (row,) = json.loads(out.read_text())
    assert row["guardrail"], "the extraction should be rewritten"
    g = row["guardrail"][0]
    assert g["kind"] == "instructions" and g["reason"] == "instructions_echoed"
    assert g["source"]["echo_from"] == ["system_prompt"]  # the prompt, not a node's task
    assert g["source"]["shape"] in ("question", "statement") and g["source"]["words"] > 0
    assert set(g["source"]) <= {"shape", "words", "after_spoken", "echo_from", "echo_runs",
                                "echo_spans_before"}  # fmt: skip
