"""The crew's Temporal activity (D37), with the fake LLM: no provider, no server needed."""

from pathlib import Path

import pytest
import yaml
from temporalio.testing import ActivityEnvironment

from postcall_crew.llms import FakeLLM
from postcall_crew.worker import llm_for, run_crew
from postcall_models import CREW_ACTIVITY, CrewInput, CrewResult, Turn

REPO = Path(__file__).resolve().parents[3]


def crew_input() -> CrewInput:
    d = yaml.safe_load((REPO / "deployments/it-helpdesk-demo/deployment.yaml").read_text())
    turns = [Turn(seq=0, role="caller", text="My laptop is broken, I'm [NAME].")]
    return CrewInput.from_deployment(d, "call-9", turns, [])


def test_the_activity_has_the_name_the_workflow_calls() -> None:
    assert run_crew.__temporal_activity_definition.name == CREW_ACTIVITY  # type: ignore[attr-defined]


def test_the_activity_runs_the_crew(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POSTCALL_CREW_LLM", "fake")
    result = ActivityEnvironment().run(run_crew, crew_input())
    assert isinstance(result, CrewResult) and result.call_id == "call-9"
    assert result.followup.channel == "email" and result.usage.source == "estimate"


def test_production_uses_the_deployments_model() -> None:
    inp = crew_input()
    assert isinstance(llm_for(inp, {"POSTCALL_CREW_LLM": "fake"}), FakeLLM)
    real = llm_for(inp, {})
    assert type(real).__name__ == "AnthropicCompletion" and real.model == "claude-haiku-5-5"
