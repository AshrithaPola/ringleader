"""The crew's Temporal activity (D37), with the fake LLM: no provider, no server needed."""

import asyncio
import base64
import os
from pathlib import Path

import pytest
import yaml
from temporalio.testing import ActivityEnvironment

from postcall_crew import worker
from postcall_crew.llms import FakeLLM
from postcall_crew.worker import llm_for, run_crew
from postcall_models import CREW_ACTIVITY, CrewInput, CrewResult, Turn
from postcall_models.codec import ENCODING, encrypted_data_converter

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


def test_the_crew_worker_refuses_to_start_without_the_payload_key() -> None:
    with pytest.raises(SystemExit, match="TEMPORAL_PAYLOAD_KEY is not set"):
        asyncio.run(worker.main({}))


def test_the_crew_worker_encrypts_with_the_platforms_codec() -> None:
    key = base64.b64encode(os.urandom(32)).decode()
    conv = encrypted_data_converter({"TEMPORAL_PAYLOAD_KEY": key})
    [p] = asyncio.run(conv.encode(["[NAME] here"]))
    assert p.metadata["encoding"] == ENCODING and b"NAME" not in p.data
