"""Load and validate a deployment.yaml.

Shape is enforced by the generated models (JSON Schema is the source of truth).
Rules JSON Schema cannot express are checked here, after the shape is known to be valid.
"""

from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import ValidationError

from voice_runtime.config.models import Deployment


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
        problems = [
            f"{'.'.join(str(p) for p in err['loc']) or '<root>'}: {err['msg']}"
            for err in e.errors()
        ]
        raise DeploymentConfigError(path, problems) from e
    problems = _semantic_problems(deployment)
    if problems:
        raise DeploymentConfigError(path, problems)
    return deployment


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
    return problems
