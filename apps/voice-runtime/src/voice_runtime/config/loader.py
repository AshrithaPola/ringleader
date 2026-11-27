"""Load and validate a deployment.yaml.

Shape is enforced by the generated models (JSON Schema is the source of truth).
Rules JSON Schema cannot express are checked here, after the shape is known to be valid.
"""

from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import ValidationError
from pydantic_core import ErrorDetails

from voice_runtime.config.models import Deployment

# Limits of the providers/models the runtime wires, which the provider-neutral schema can't know.
AURA_SPEED_RANGE = (0.7, 1.5)
# Anthropic 400s on these for current Claude models (and on every model from API 2026-10-21).
ANTHROPIC_UNSUPPORTED_PARAMS = {"temperature", "top_p", "top_k"}


class DeploymentConfigError(Exception):
    """Raised with one human-readable line per problem, prefixed by the field path."""

    def __init__(self, path: Path, problems: list[str]) -> None:
        self.problems = problems
        super().__init__(
            f"{path}: invalid deployment config\n" + "\n".join(f"  - {p}" for p in problems)
        )


def load_deployment(path: Path) -> Deployment:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise DeploymentConfigError(path, [f"not valid YAML: {e}"]) from e
    try:
        deployment = Deployment.model_validate(raw)
    except ValidationError as e:
        problems = [_explain(err, raw) for err in e.errors()]
        raise DeploymentConfigError(path, problems) from e
    problems = _semantic_problems(deployment)
    if problems:
        raise DeploymentConfigError(path, problems)
    return deployment


def _explain(err: ErrorDetails, raw: Any) -> str:
    loc = err["loc"]
    where = ".".join(str(p) for p in loc) or "<root>"
    llm = raw.get("providers", {}).get("llm", {}) if isinstance(raw, dict) else {}
    if (
        err["type"] == "extra_forbidden"
        and loc[:2] == ("providers", "llm")
        and loc[-1] in ANTHROPIC_UNSUPPORTED_PARAMS
        and isinstance(llm, dict)
        and llm.get("provider") == "anthropic"
    ):
        return f"{where}: not supported by {llm.get('model')} (Anthropic rejects sampling parameters); remove it"
    return f"{where}: {err['msg']}"


def _provider_problems(d: Deployment) -> list[str]:
    problems = []
    stt, tts = d.providers.stt, d.providers.tts
    if stt.provider == "deepgram" and not stt.model.startswith("flux-"):
        problems.append(f"providers.stt.model: {stt.model!r} is not a Deepgram Flux model (flux-*)")
    if tts.provider == "deepgram":
        lo, hi = AURA_SPEED_RANGE
        if tts.speed is not None and not lo <= tts.speed <= hi:
            problems.append(
                f"providers.tts.speed: Deepgram Aura supports {lo} to {hi}, got {tts.speed}"
            )
        if not tts.voice_id.startswith("aura-"):
            problems.append(
                f"providers.tts.voice_id: {tts.voice_id!r} is not a Deepgram Aura voice"
            )
    return problems


def _semantic_problems(d: Deployment) -> list[str]:
    problems = []
    try:
        ZoneInfo(d.business_hours.timezone)
    except ZoneInfoNotFoundError:
        problems.append(f"business_hours.timezone: unknown IANA zone {d.business_hours.timezone!r}")

    for day, ranges in d.business_hours.weekly:
        for i, r in enumerate(ranges):
            if r.open >= r.close:  # zero-padded HH:MM compares correctly as strings
                problems.append(
                    f"business_hours.weekly.{day}.{i}: open {r.open} is not before close {r.close}"
                )

    unknown = sorted(set(d.verification.required_for_tools) - set(d.tools.enabled))
    if unknown:
        problems.append(
            f"verification.required_for_tools: not in tools.enabled: {', '.join(unknown)}"
        )

    lb = d.latency_budget
    if lb.time_to_first_audio_p50_ms > lb.time_to_first_audio_p95_ms:
        problems.append(
            "latency_budget: time_to_first_audio_p50_ms must be <= time_to_first_audio_p95_ms"
        )
    if d.pii_redaction.strategy == "hash":
        problems.append(
            "pii_redaction.strategy: 'hash' is not supported by this runtime yet; use mask or remove"
        )
    return problems + _provider_problems(d)
