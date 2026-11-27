"""Load and validate a deployment.yaml.

Shape is enforced by the generated models (JSON Schema is the source of truth).
Rules JSON Schema cannot express are checked here, after the shape is known to be valid.
"""

import json
from functools import cache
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
TOOL_SCHEMA = Path(__file__).resolve().parents[5] / "packages/tool-schema/tools.schema.json"
GLOBAL_FUNCTIONS = {"escalate_to_human"}  # available in every node


@cache
def _tool_catalog() -> dict[str, dict[str, Any]]:
    catalog: dict[str, dict[str, Any]] = json.loads(TOOL_SCHEMA.read_text())["x-tools"]
    return catalog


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
    return problems + _provider_problems(d) + _flow_problems(d)


def _flow_problems(d: Deployment) -> list[str]:
    """A YAML conversation graph (D26) must be closed, use enabled tools, and keep every tool
    that needs a verified caller behind verification."""
    flow = d.flow
    if flow is None:
        return []
    problems = []
    catalog = _tool_catalog()
    enabled = set(d.tools.enabled)
    gated = {t for t, e in catalog.items() if e["requires_verified_caller"]}
    gated |= set(d.verification.required_for_tools)
    nodes = flow.nodes
    if flow.start not in nodes:
        problems.append(f"flow.start: no node named {flow.start!r}")
    elif nodes[flow.start].requires_verified:
        problems.append("flow.start: the first node can't require a verified caller")
    for name, node in nodes.items():
        where = f"flow.nodes.{name}"
        tools = node.tools or []
        for tool in tools:
            if tool not in enabled:
                problems.append(f"{where}.tools: {tool!r} is not in tools.enabled")
            if tool in gated and not node.requires_verified:
                problems.append(
                    f"{where}: exposes {tool!r}, which needs a verified caller; "
                    "set requires_verified: true"
                )
        for tool, target in (node.next or {}).items():
            if tool not in tools:
                problems.append(f"{where}.next: {tool!r} is not one of this node's tools")
            if target not in nodes:
                problems.append(f"{where}.next.{tool}: no node named {target!r}")
        if node.on_verified is not None:
            if not any(catalog.get(t, {}).get("verifies") for t in tools):
                problems.append(f"{where}.on_verified: the node has no verification tool")
            if node.on_verified not in nodes:
                problems.append(f"{where}.on_verified: no node named {node.on_verified!r}")
        seen = set(tools) | GLOBAL_FUNCTIONS
        for i, choice in enumerate(node.choices or []):
            if choice.name in seen:
                problems.append(f"{where}.choices.{i}: name {choice.name!r} is already used here")
            seen.add(choice.name)
            if choice.to not in nodes:
                problems.append(f"{where}.choices.{i}: no node named {choice.to!r}")
    return problems
