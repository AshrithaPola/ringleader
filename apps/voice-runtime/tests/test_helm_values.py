"""Helm values from deployment.yaml (D51): what the chart gets for each customer."""

from pathlib import Path

import pytest
import yaml

from voice_runtime import helm_values

REPO = helm_values.REPO


def _values(customer: str) -> dict[str, object]:
    _, text = helm_values.render(REPO / f"deployments/{customer}/deployment.yaml")
    return yaml.safe_load(text)["customers"][customer]


def test_the_committed_values_files_match_their_deployments() -> None:
    assert helm_values.main(["--check"]) == 0


def test_the_deployment_file_is_embedded_unchanged() -> None:
    for customer in ("clinic-demo", "it-helpdesk-demo"):
        original = (REPO / f"deployments/{customer}/deployment.yaml").read_text()
        assert _values(customer)["deploymentYaml"] == original


def test_secret_keys_are_what_the_runtime_needs_and_nothing_that_isnt_secret() -> None:
    clinic, helpdesk = _values("clinic-demo"), _values("it-helpdesk-demo")
    # The clinic has an OpenAI fallback LLM (D42); the helpdesk doesn't.
    assert "OPENAI_API_KEY" in clinic["secretKeys"]  # type: ignore[operator]
    assert "OPENAI_API_KEY" not in helpdesk["secretKeys"]  # type: ignore[operator]
    for v in (clinic, helpdesk):
        assert {"DEEPGRAM_API_KEY", "TWILIO_AUTH_TOKEN", "TOOL_GATEWAY_TOKEN"} <= set(
            v["secretKeys"]  # type: ignore[arg-type]
        )
        assert not helm_values.NOT_SECRET & set(v["secretKeys"])  # type: ignore[arg-type]
        assert v["warehouseSink"] == "local" and v["crewSecretKeys"] == ["ANTHROPIC_API_KEY"]


def test_a_stale_values_file_fails_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(helm_values, "OUT_DIR", tmp_path)
    assert helm_values.main(["--write"]) == 0
    (tmp_path / "clinic-demo.yaml").write_text("customers: {}\n")
    assert helm_values.main(["--check"]) == 1
