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

from voice_runtime import safe_ids
from voice_runtime.config.models import Deployment
from voice_runtime.knowledge import KnowledgeDocError, doc_paths, load_docs

# Limits of the providers/models the runtime wires, which the provider-neutral schema can't know.
AURA_SPEED_RANGE = (0.7, 1.5)
# Anthropic 400s on these for current Claude models (and on every model from API 2026-10-21).
ANTHROPIC_UNSUPPORTED_PARAMS = {"temperature", "top_p", "top_k"}
TOOL_SCHEMA = Path(__file__).resolve().parents[5] / "packages/tool-schema/tools.schema.json"
GLOBAL_FUNCTIONS = {"escalate_to_human", "search_knowledge"}  # available in every node


@cache
def _tool_contract() -> dict[str, Any]:
    contract: dict[str, Any] = json.loads(TOOL_SCHEMA.read_text())
    return contract


def _tool_catalog() -> dict[str, dict[str, Any]]:
    catalog: dict[str, dict[str, Any]] = _tool_contract()["x-tools"]
    return catalog


class DeploymentConfigError(Exception):
    """Raised with one human-readable line per problem, prefixed by the field path."""

    def __init__(self, path: Path, problems: list[str]) -> None:
        self.problems = problems
        super().__init__(
            f"{path}: invalid deployment config\n" + "\n".join(f"  - {p}" for p in problems)
        )


def _request_fields(tool: str) -> set[str]:
    entry = _tool_catalog().get(tool)
    if entry is None:
        return set()
    return set(_tool_contract()["$defs"][entry["request"]].get("properties", {}))


def _required_fields(tool: str) -> set[str]:
    entry = _tool_catalog().get(tool)
    if entry is None:
        return set()
    return set(_tool_contract()["$defs"][entry["request"]].get("required", []))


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
    problems = _semantic_problems(deployment) + _knowledge_problems(deployment, path)
    if problems:
        raise DeploymentConfigError(path, problems)
    if deployment.knowledge:  # absolute from here on, so any process can read them (D40)
        k = deployment.knowledge
        k.docs = [str(p) for p in doc_paths(path, k.docs)] if k.docs else None
        k.labeled_set = str((path.parent / k.labeled_set).resolve()) if k.labeled_set else None
    return deployment


def _knowledge_problems(d: Deployment, path: Path) -> list[str]:
    """Knowledge docs (D40) must exist and parse; retrieval needs docs, and docs need it."""
    docs = (d.knowledge.docs if d.knowledge else None) or []
    labeled = d.knowledge.labeled_set if d.knowledge else None
    enabled = "search_knowledge" in d.tools.enabled
    problems = []
    if docs and not enabled:
        problems.append("knowledge.docs: add search_knowledge to tools.enabled to use them")
    if enabled and not docs:
        problems.append("tools.enabled: search_knowledge needs knowledge.docs")
    try:
        load_docs(path, d.customer.id, docs)
    except (KnowledgeDocError, OSError) as e:
        problems.append(f"knowledge.docs: {e}")
    if labeled and not (path.parent / labeled).is_file():
        problems.append(f"knowledge.labeled_set: no file {labeled}")
    return problems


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
    fallback = d.providers.llm_fallback
    primary = d.providers.llm
    if fallback and (fallback.provider, fallback.model) == (primary.provider, primary.model):
        problems.append(
            "providers.llm_fallback: must differ from providers.llm in provider or model (D42)"
        )
    for where, llm in (("llm", primary), ("llm_fallback", fallback)):
        if llm and llm.effort == "none" and llm.provider != "groq":
            problems.append(
                f"providers.{where}.effort: 'none' is a Groq setting; omit effort for {llm.provider}"
            )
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


def _post_call_problems(d: Deployment) -> list[str]:
    ids = [c.id for c in d.post_call.qa_checklist]
    repeated = sorted({i for i in ids if ids.count(i) > 1})
    if repeated:
        return [f"post_call.qa_checklist: ids repeat: {', '.join(repeated)}"]
    return []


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
    problems += safe_ids.problems(d.pii_redaction.safe_id_patterns or [])
    return problems + _provider_problems(d) + _flow_problems(d) + _post_call_problems(d)


def _flow_problems(d: Deployment) -> list[str]:
    """A YAML conversation graph (D26, D31) must be closed, use enabled tools, keep every tool
    that needs a verified caller behind verification, and only pick or fill from what exists."""
    # Here, not at the top: readback needs hours, which needs this package (a cycle otherwise).
    from voice_runtime.readback import FIELD
    from voice_runtime.readback import fields as readback_fields

    flow = d.flow
    problems = []
    catalog = _tool_catalog()
    enabled = set(d.tools.enabled)
    gated = {t for t, e in catalog.items() if e["requires_verified_caller"]}
    gated |= set(d.verification.required_for_tools)
    nodes = flow.nodes
    offers = flow.offers or {}
    picks = {arg for n in nodes.values() for c in n.choices or [] for arg in c.pick or {}}
    notes = {arg for n in nodes.values() for c in n.choices or [] for arg in c.notes or {}}
    if flow.start not in nodes:
        problems.append(f"flow.start: no node named {flow.start!r}")
    elif nodes[flow.start].requires_verified:
        problems.append("flow.start: the first node can't require a verified caller")
    for name, node in nodes.items():
        where = f"flow.nodes.{name}"
        tools = node.tools or []
        for tool in tools:
            if catalog.get(tool, {}).get("runtime_only"):
                problems.append(f"{where}.tools: {tool!r} is called by the runtime, never the LLM")
            if tool in GLOBAL_FUNCTIONS:
                problems.append(f"{where}.tools: {tool!r} is available in every node; remove it")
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
            for arg, wanted in (choice.pick or {}).items():
                if wanted not in offers:
                    problems.append(f"{where}.choices.{i}.pick.{arg}: no offers list {wanted!r}")
            if choice.by_time and len(choice.pick or {}) != 1:
                problems.append(f"{where}.choices.{i}.by_time: needs exactly one pick")
            for arg in set(choice.notes or {}) & set(choice.pick or {}):
                problems.append(f"{where}.choices.{i}.notes.{arg}: already a pick")
        for tool, fields in (node.fill or {}).items():
            if tool not in tools:
                problems.append(f"{where}.fill: {tool!r} is not one of this node's tools")
                continue
            request = _request_fields(tool)
            for field, pick in fields.items():
                if field not in request:
                    problems.append(f"{where}.fill.{tool}: {tool} has no field {field!r}")
                if pick not in picks:
                    problems.append(f"{where}.fill.{tool}.{field}: no choice picks {pick!r}")
        for tool, fields in (node.noted or {}).items():
            if tool not in tools:
                problems.append(f"{where}.noted: {tool!r} is not one of this node's tools")
                continue
            request, required = _request_fields(tool), _required_fields(tool)
            for field, note in fields.items():
                if field not in request:
                    problems.append(f"{where}.noted.{tool}: {tool} has no field {field!r}")
                elif field in required or field in (node.fill or {}).get(tool, {}):
                    problems.append(f"{where}.noted.{tool}.{field}: only optional fields")
                if note not in notes:
                    problems.append(f"{where}.noted.{tool}.{field}: no choice notes {note!r}")
        for tool in node.confirm or []:
            if tool not in tools:
                problems.append(f"{where}.confirm: {tool!r} is not one of this node's tools")
        if node.confirm and not node.readback:
            problems.append(f"{where}.confirm: needs a readback for the caller to confirm")
        if node.readback:
            picked_lists = {o for n in nodes.values() for c in n.choices or []
                            for o in (c.pick or {}).values()}  # fmt: skip
            for listed, _field, _fmt in readback_fields(node.readback):
                if listed not in picked_lists:
                    problems.append(
                        f"{where}.readback: {{{listed}...}} is not an offers list a choice picks from"
                    )
            if "{" in FIELD.sub("", node.readback):
                problems.append(
                    f"{where}.readback: placeholders are {{list.field}}, {{list.field:date}} "
                    "or {list.field:time}"
                )
        if node.day_search:
            search = node.day_search
            where_s = f"{where}.day_search"
            if search.tool not in tools:
                problems.append(f"{where_s}: {search.tool!r} is not one of this node's tools")
            else:
                request = _request_fields(search.tool)
                for field in search.args:
                    if field not in request:
                        problems.append(f"{where_s}.args: {search.tool} has no field {field!r}")
            sources = set(search.args.values())
            if not sources & {"day", "day_from", "day_to"}:
                problems.append(f"{where_s}.args: one field must take the day")
            if ("day_from" in sources) != ("day_to" in sources):
                problems.append(f"{where_s}.args: day_from and day_to go together")
            if search.nearest_days and not {"day_from", "day_to"} <= sources:
                problems.append(f"{where_s}.nearest_days: needs day_from and day_to in args")
            results = offers.get(search.offers)
            if results is None:
                problems.append(f"{where_s}.offers: no offers list {search.offers!r}")
            else:
                if not results.when:
                    problems.append(f"{where_s}.offers: {search.offers!r} needs `when`")
                if not any(s.tool == search.tool for s in results.from_):
                    problems.append(
                        f"{where_s}.offers: {search.offers!r} takes nothing from {search.tool!r}"
                    )
        for code, route in (node.on_error or {}).items():
            if not tools:
                problems.append(f"{where}.on_error: the node has no tools")
            if route.to not in nodes:
                problems.append(f"{where}.on_error.{code}: no node named {route.to!r}")
    for name, offer in offers.items():
        for i, source in enumerate(offer.from_):
            if source.tool not in enabled:
                problems.append(
                    f"flow.offers.{name}.from.{i}: {source.tool!r} is not in tools.enabled"
                )
    return problems
