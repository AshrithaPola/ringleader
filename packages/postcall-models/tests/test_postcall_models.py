"""The crew's contract, checked from the main workspace against the validated deployments."""

import ast
import json
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from evals.cost import LLM_PER_MTOK, PRICES_AS_OF
from postcall_models import (
    CallEvent,
    ChecklistItem,
    CheckResult,
    CrewInput,
    CrewResult,
    QAScore,
    ToolEvent,
    Turn,
)
from voice_runtime.config import DeploymentConfigError, load_deployment

ROOT = Path(__file__).resolve().parents[3]
PATHS = sorted(ROOT.glob("deployments/*/deployment.yaml"))
TURNS = [Turn(seq=0, role="agent", text="Hello"), Turn(seq=1, role="caller", text="I'm [NAME].")]
EVENTS = [ToolEvent(tool="verify_caller", outcome="ok", at=datetime(2026, 1, 5, tzinfo=UTC))]


@pytest.mark.parametrize("path", PATHS, ids=lambda p: p.parent.name)
def test_every_deployment_maps_to_a_crew_input(path: Path) -> None:
    d = load_deployment(path)
    inp = CrewInput.from_deployment(d.model_dump(mode="json", by_alias=True), "c1", TURNS, EVENTS)
    assert inp.customer_id == d.customer.id
    assert [c.id for c in inp.checklist] == [c.id for c in d.post_call.qa_checklist]
    assert inp.llm_model == f"{d.post_call.llm.provider}/{d.post_call.llm.model}"
    assert inp.followup_channel == d.post_call.followup.channel
    # The crew's dry run reads the raw YAML; it must map to the same input.
    raw = CrewInput.from_deployment(yaml.safe_load(path.read_text()), "c1", TURNS, EVENTS)
    assert raw == inp


def test_a_repeated_checklist_id_fails_at_load(tmp_path: Path) -> None:
    text = PATHS[0].read_text().replace("- id: read_back", "- id: verified_before_changes")
    (tmp_path / "deployment.yaml").write_text(text)
    with pytest.raises(DeploymentConfigError, match="ids repeat: verified_before_changes"):
        load_deployment(tmp_path / "deployment.yaml")


def test_the_crew_input_refuses_text_not_redacted_by_both_passes() -> None:
    d = yaml.safe_load(PATHS[0].read_text())
    data = CrewInput.from_deployment(d, "c1", TURNS, EVENTS).model_dump()
    with pytest.raises(ValidationError):
        CrewInput.model_validate({**data, "redaction": "rules"})


def test_a_stored_result_round_trips() -> None:
    result = {
        "call_id": "c1", "customer_id": "x", "crew_version": "crew-1",
        "summary": {"intent": "book", "outcome": "booked", "resolved": True,
                    "escalation_reason": None, "sentiment": "positive", "summary": "Booked."},
        "qa": {"checks": [{"id": "a", "result": "fail", "evidence": "[2]"}]},
        "followup": {"channel": "sms", "subject": None, "body": "Booked."},
        "usage": {"model": "m", "input_tokens": 1, "output_tokens": 1, "requests": 3,
                  "usd": 0.0, "source": "estimate"},
    }  # fmt: skip
    r = CrewResult.model_validate(result)
    dumped = r.model_dump(mode="json")
    assert dumped["qa"]["score"] == 0.0 and dumped["qa"]["failed"] == ["a"]
    assert CrewResult.model_validate(dumped) == r


def test_the_crew_and_the_evals_price_claude_the_same() -> None:
    """Two environments, one price list: the crew's copy must match the evals' (D34)."""
    tree = ast.parse((ROOT / "apps/postcall-crew/src/postcall_crew/cost.py").read_text())
    found = {
        t.id: ast.literal_eval(node.value)
        for node in tree.body
        if isinstance(node, ast.Assign)
        for t in node.targets
        if isinstance(t, ast.Name) and t.id in ("LLM_PER_MTOK", "PRICES_AS_OF")
    }
    assert found == {"LLM_PER_MTOK": LLM_PER_MTOK, "PRICES_AS_OF": PRICES_AS_OF}
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", PRICES_AS_OF)


# -- QAScore.against and the call's events (D76) ------------------------------------------

AT = datetime(2026, 12, 9, 22, 4, 5, tzinfo=UTC)
STARTED = CallEvent(kind="transfer", name="warm", outcome="started", at=AT,
                    reason="caller_requested")  # fmt: skip
CHECKLIST = [ChecklistItem(id="correct_escalation", check="Went to a person when asked."),
             ChecklistItem(id="read_back", check="Read the time back.")]  # fmt: skip


@pytest.mark.parametrize(
    "evidence",
    [
        "[3] caller asked for a person; agent did not transfer",
        "Ava never escalated the call.",
        "No transfer occurred after [3].",
        "The caller was never handed off to the front desk.",
        "Transfer never happened.",
    ],
)
def test_a_no_transfer_fail_is_na_when_the_events_show_one_started(evidence: str) -> None:
    qa = QAScore(checks=[CheckResult(id="correct_escalation", result="fail", evidence=evidence),
                         CheckResult(id="read_back", result="fail", evidence="[2] no read-back")])  # fmt: skip
    got = {c.id: c for c in qa.against(CHECKLIST, None, [STARTED]).checks}
    assert got["correct_escalation"].result == "n/a"
    assert "warm transfer started at 22:04:05, reason caller_requested" in (
        got["correct_escalation"].evidence
    )
    assert got["read_back"].result == "fail"  # unrelated fails stand


@pytest.mark.parametrize(
    "evidence",
    [
        "[5] Ava transferred a caller who only asked about hours.",
        "Transferred without verifying first, when the caller had not asked.",
    ],
)
def test_a_fail_about_a_transfer_that_did_happen_stands(evidence: str) -> None:
    qa = QAScore(checks=[CheckResult(id="correct_escalation", result="fail", evidence=evidence),
                         CheckResult(id="read_back", result="pass", evidence="[2]")])  # fmt: skip
    assert qa.against(CHECKLIST, None, [STARTED]).failed == ["correct_escalation"]


def test_without_call_events_against_is_unchanged() -> None:
    qa = QAScore(checks=[CheckResult(id="correct_escalation", result="fail",
                                     evidence="agent did not transfer"),
                         CheckResult(id="read_back", result="pass", evidence="[2]")])  # fmt: skip
    assert qa.against(CHECKLIST).failed == ["correct_escalation"]


def test_a_crew_input_from_before_call_events_still_loads() -> None:
    clinic = yaml.safe_load((ROOT / "deployments/clinic-demo/deployment.yaml").read_text())
    data = json.loads(CrewInput.from_deployment(clinic, "c", TURNS, EVENTS).model_dump_json())
    data.pop("call_events")
    assert CrewInput.model_validate(data).call_events == []
