"""The tool gateway's tools as the LLM sees them, and one call to the gateway as the LLM hears it.

Parameters come from the shared contract (packages/tool-schema). The conversation graph
(flows.py) decides which tools a node exposes; this module only builds their schemas and turns
gateway outcomes into results the LLM can relay to the caller.
"""

import time
import uuid
from typing import Any

from loguru import logger
from opentelemetry.trace import SpanKind, Status, StatusCode
from pydantic import ValidationError

from voice_runtime.gateway import GatewayClient, GatewayUnavailable, ToolError, catalog, contract
from voice_runtime.observability import TOOL_CALLS, TOOL_LATENCY
from voice_runtime.tracing import tracer

UNAVAILABLE = (
    "The system behind this isn't responding. Apologize, don't promise anything was "
    "changed, and offer to transfer the caller to the front desk."
)
# Keys the LLM never sees: set by code.
HIDDEN = {"idempotency_key"}
SCHEMA_KEYS = {"type", "description", "enum", "format", "minimum", "maximum", "minLength",
               "maxLength", "default", "items", "properties", "required"}  # fmt: skip


def _inline(schema: dict[str, Any]) -> dict[str, Any]:
    """Resolve $refs and drop non-standard keywords: LLM tool schemas must be self-contained."""
    if "$ref" in schema:
        target = contract()["$defs"][schema["$ref"].rsplit("/", 1)[-1]]
        merged = {**target, **{k: v for k, v in schema.items() if k != "$ref"}}
        return _inline(merged)
    out: dict[str, Any] = {}
    for key, value in schema.items():
        if key not in SCHEMA_KEYS:
            continue
        if key == "properties":
            out[key] = {k: _inline(v) for k, v in value.items() if k not in HIDDEN}
        elif key == "items":
            out[key] = _inline(value)
        elif key == "required":
            out[key] = [r for r in value if r not in HIDDEN]
        else:
            out[key] = value
    return out


def llm_parameters(tool: str) -> tuple[str, dict[str, Any], list[str]]:
    """(description, properties, required) for a contract tool, self-contained for the LLM."""
    entry = catalog()[tool]
    request = contract()["$defs"][entry["request"]]
    params = _inline(request)
    # Fields the runtime fills from another (an embedding, its model): never the LLM's (D40).
    embeds = entry.get("embeds") or {}
    hidden = {embeds.get("into"), embeds.get("model_field")} - {None}
    required = [r for r in params.get("required", []) if r not in hidden]
    properties = {k: v for k, v in params.get("properties", {}).items() if k not in hidden}
    return (
        request.get("description", tool),
        {k: v if k in required else nullable(v) for k, v in properties.items()},
        required,
    )


def nullable(schema: dict[str, Any]) -> dict[str, Any]:
    """An optional field the LLM may send as null (D77): gpt-oss sends `"visit_reason": null`
    for "not given", and Groq refuses a tool call whose arguments don't match the schema.
    call_tool drops nulls, so the gateway's contract never sees one."""
    kind = schema.get("type")
    if not isinstance(kind, str) or kind == "null":
        return schema
    out = {**schema, "type": [kind, "null"]}
    if isinstance(schema.get("enum"), list) and None not in schema["enum"]:
        out["enum"] = [*schema["enum"], None]
    return out


def name_fields(tool: str) -> list[str]:
    """Request fields that hold a person's name (x-phi [NAME]), so redaction can learn them."""
    request = contract()["$defs"][catalog()[tool]["request"]]
    return [k for k, v in request.get("properties", {}).items() if v.get("x-phi") == "[NAME]"]


def idempotency_key(client: GatewayClient, tool: str) -> str:
    """A fresh key per decision. Our own HTTP retry reuses it (same body); if the LLM decides the
    same change again, the gateway recognises it by what it did in this call (D23)."""
    return f"{client.call_id}:{tool}:{uuid.uuid4().hex}"


async def call_tool(client: GatewayClient, tool: str, args: dict[str, Any]) -> dict[str, Any]:
    """Run a gateway tool. Always returns: the response, or {"error", "message", ...}."""
    args = {k: v for k, v in args.items() if v is not None}  # an optional field left out (D77)
    if catalog()[tool]["changes_records"]:
        args = {**args, "idempotency_key": idempotency_key(client, tool)}
    attributes = {"tool.name": tool, "call.id": client.call_id}
    with tracer().start_as_current_span(
        f"tool {tool}", kind=SpanKind.CLIENT, attributes=attributes
    ) as span:
        started = time.perf_counter()
        result, outcome = await _call(client, tool, args)
        seconds = time.perf_counter() - started
        TOOL_LATENCY.labels(client.deployment_id, tool).observe(seconds)
        span.set_attribute("tool.outcome", outcome)
        if outcome == "unavailable":
            span.set_status(Status(StatusCode.ERROR, "gateway unavailable"))
    TOOL_CALLS.labels(client.deployment_id, tool, outcome).inc()
    # Never arguments or results: PHI. The duration is what the caller waited (load test, D44).
    logger.info("tool call", tool=tool, outcome=outcome, ms=round(seconds * 1000, 1))
    return result


async def _call(
    client: GatewayClient, tool: str, args: dict[str, Any]
) -> tuple[dict[str, Any], str]:
    result: dict[str, Any]
    try:
        result = await client.call(tool, args)
        outcome = "ok"
    except ValidationError as e:
        # Field names only: the rejected values are what the caller said.
        fields = sorted({".".join(str(p) for p in err["loc"]) for err in e.errors()})
        result = {"error": "invalid_request", "message": f"Fix these fields: {fields}"}
        outcome = "invalid_request"
    except ToolError as e:
        result = {"error": e.code, "message": e.message}
        if e.alternatives:
            result["alternatives"] = e.alternatives
        outcome = e.code
    except GatewayUnavailable:
        result = {"error": "unavailable", "message": UNAVAILABLE}
        outcome = "unavailable"
    return result, outcome
