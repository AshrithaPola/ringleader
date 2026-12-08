import json
from pathlib import Path
from typing import Any

import jsonschema
import pytest
import yaml

from voice_runtime.config import DeploymentConfigError, load_deployment

REPO = Path(__file__).resolve().parents[3]
SCHEMA = json.loads((REPO / "packages/deployment-schema/deployment.schema.json").read_text())
DEPLOYMENTS = sorted(REPO.glob("deployments/*/deployment.yaml"))
CLINIC = REPO / "deployments/clinic-demo/deployment.yaml"


def _write_variant(tmp_path: Path, mutate: Any) -> Path:
    raw = yaml.safe_load(CLINIC.read_text())
    mutate(raw)
    out = tmp_path / "deployment.yaml"
    out.write_text(yaml.safe_dump(raw))
    return out


@pytest.mark.parametrize("path", DEPLOYMENTS, ids=lambda p: p.parent.name)
def test_every_deployment_is_valid(path: Path) -> None:
    raw = yaml.safe_load(path.read_text())
    jsonschema.validate(raw, SCHEMA)  # the raw schema, as TypeScript consumers will see it
    assert load_deployment(path).customer.id == path.parent.name


def test_clinic_values_parse() -> None:
    d = load_deployment(CLINIC)
    assert d.providers.llm.provider == "groq"  # the default (D53)
    assert d.providers.llm_fallback and d.providers.llm_fallback.provider == "groq"
    assert d.post_call.llm.provider == "groq"
    assert "book_appointment" in d.verification.required_for_tools
    assert d.business_hours.weekly.sun == []


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        (lambda r: r["customer"].pop("id"), "customer.id: Field required"),
        (lambda r: r["providers"]["llm"].update(provider="clippy"), "providers.llm.provider"),
        (lambda r: r["escalation"].update(handoff_number="555-0143"), "escalation.handoff_number"),
        (lambda r: r.update(surprise=True), "surprise: Extra inputs are not permitted"),
        (lambda r: r["business_hours"].update(timezone="Mars/Olympus"), "unknown IANA zone"),
        (
            lambda r: r["business_hours"]["weekly"].update(
                mon=[{"open": "17:00", "close": "08:00"}]
            ),
            "business_hours.weekly.mon.0",
        ),
        (
            lambda r: r["verification"]["required_for_tools"].append("delete_everything"),
            "not in tools.enabled: delete_everything",
        ),
        (
            lambda r: r["latency_budget"].update(time_to_first_audio_p50_ms=2000),
            "p50_ms must be <=",
        ),
        # Provider/model capabilities the schema can't express.
        (
            lambda r: r["providers"]["llm"].update(
                provider="anthropic", model="claude-haiku-5-5", temperature=0.3
            ),
            "providers.llm.temperature: not supported by claude-haiku-5-5",
        ),
        (
            lambda r: r["providers"]["llm"].update(
                provider="anthropic", model="claude-haiku-5-5", top_p=0.9
            ),
            "providers.llm.top_p: not supported by claude-haiku-5-5",
        ),
        (
            lambda r: r["providers"]["tts"].update(speed=1.8),
            "providers.tts.speed: Deepgram Aura supports 0.7 to 1.5, got 1.8",
        ),
        (
            lambda r: r["providers"]["tts"].update(voice_id="sonic-english"),
            "not a Deepgram Aura voice",
        ),
        (
            lambda r: r["providers"]["stt"].update(model="nova-3"),
            "not a Deepgram Flux model",
        ),
        (lambda r: r.pop("confirmation"), "confirmation: Field required"),
        (
            lambda r: r["confirmation"].update(spell_fields=["date_of_birth"]),
            "confirmation.spell_fields.0",
        ),
        (
            lambda r: r["pii_redaction"].update(strategy="hash"),
            "pii_redaction.strategy: 'hash' is not supported",
        ),
        (
            lambda r: r["pii_redaction"].update(
                safe_id_patterns=[{"name": "code", "pattern": "[0-9]+", "examples": ["12345"]}]
            ),
            "safe_id_patterns.0 (code): too broad, it would keep caller data such as 2025550143",
        ),
        (
            lambda r: r["pii_redaction"].update(
                safe_id_patterns=[{"name": "code", "pattern": "AB-[0-9]{3}", "examples": ["AB-12"]}]
            ),
            "safe_id_patterns.0 (code): does not match its examples: AB-12",
        ),
        (
            lambda r: r["pii_redaction"].update(
                safe_id_patterns=[{"name": "code", "pattern": "AB-[0-9", "examples": ["AB-1"]}]
            ),
            "safe_id_patterns.0 (code): not a valid regular expression",
        ),
    ],
    ids=[
        "missing",
        "bad-enum",
        "bad-phone",
        "unknown-key",
        "tz",
        "hours",
        "tool-subset",
        "p50>p95",
        "temperature-on-claude",
        "top_p-on-claude",
        "aura-speed",
        "aura-voice",
        "flux-model",
        "no-confirmation",
        "spell-dob",
        "redaction-hash",
        "safe-id-too-broad",
        "safe-id-misses-example",
        "safe-id-bad-regex",
    ],
)
def test_invalid_config_fails_clearly(tmp_path: Path, mutate: Any, expected: str) -> None:
    with pytest.raises(DeploymentConfigError) as exc:
        load_deployment(_write_variant(tmp_path, mutate))
    assert expected in str(exc.value)


def test_cli_exit_codes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from voice_runtime.config.__main__ import main

    assert main([str(CLINIC)]) == 0
    bad = _write_variant(tmp_path, lambda r: r.pop("agent"))
    assert main([str(bad)]) == 1
    assert "agent: Field required" in capsys.readouterr().err
