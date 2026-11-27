"""LLM tools for a deployment, backed by the tool gateway.

Each tool the deployment enables becomes a Pipecat FunctionSchema whose parameters come from
the shared contract (packages/tool-schema). The handler adds what the LLM must never choose
(the idempotency key; the caller's identity lives in the gateway's verified session), calls
the gateway, and hands the LLM either the result or a refusal it can explain to the caller.
"""

import re
from collections.abc import Awaitable, Callable
from typing import Any

from loguru import logger
from pipecat.adapters.llm.schemas.function_schema import FunctionSchema
from pipecat.frames.frames import FunctionCallResultProperties
from pipecat.services.llm_service import FunctionCallParams
from pydantic import ValidationError

from voice_runtime.config import Deployment
from voice_runtime.gateway import GatewayClient, GatewayUnavailable, ToolError, catalog, contract

UNAVAILABLE = (
    "The clinic's booking system isn't responding. Apologize, don't promise anything was "
    "changed, and offer to transfer the caller to the front desk."
)
# Keys the LLM never sees: set by code, or PHI-only bookkeeping for the audit log.
HIDDEN = {"idempotency_key"}
SCHEMA_KEYS = {"type", "description", "enum", "format", "minimum", "maximum", "minLength",
               "maxLength", "default", "items", "properties", "required"}  # fmt: skip

Transfer = Callable[[str], Awaitable[None]]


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


def llm_schema(
    tool: str, handler: Callable[[FunctionCallParams], Awaitable[None]] | None = None
) -> FunctionSchema:
    request = contract()["$defs"][catalog()[tool]["request"]]
    params = _inline(request)
    return FunctionSchema(
        name=tool,
        description=request.get("description", tool),
        properties=params.get("properties", {}),
        required=params.get("required", []),
        handler=handler,
    )


def _idempotency_key(client: GatewayClient, tool_call_id: str) -> str:
    # Same LLM tool call -> same key, so a retry (ours or the LLM's re-run) can't book twice.
    return re.sub(r"[^A-Za-z0-9:_.-]", "-", f"{client.call_id}:{tool_call_id}")[:200]


def _handler(
    tool: str, client: GatewayClient, transfer: Transfer | None
) -> Callable[[FunctionCallParams], Awaitable[None]]:
    changes = catalog()[tool]["changes_bookings"]

    async def handle(params: FunctionCallParams) -> None:
        args = dict(params.arguments)
        if changes:
            args["idempotency_key"] = _idempotency_key(client, params.tool_call_id)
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
        logger.info("tool call", tool=tool, outcome=outcome)  # never arguments or results: PHI

        if tool == "escalate_to_human" and outcome == "ok" and transfer:
            # The phone provider speaks the handoff line; the LLM shouldn't talk over it.
            await params.result_callback(
                {**result, "status": "transferring"},
                properties=FunctionCallResultProperties(run_llm=False),
            )
            try:
                await transfer(result["handoff_message"])
            except Exception as e:
                logger.error("transfer from tool failed", error=type(e).__name__)
            return
        await params.result_callback(result)

    return handle


def tools_for(
    d: Deployment, client: GatewayClient | None, transfer: Transfer | None = None
) -> list[FunctionSchema]:
    """The deployment's enabled tools, in contract order. None without a gateway."""
    if client is None:
        return []
    enabled = set(d.tools.enabled)
    unknown = enabled - catalog().keys()
    if unknown:
        raise ValueError(f"tools.enabled has tools the gateway doesn't: {sorted(unknown)}")
    schemas = []
    for tool in catalog():
        if tool in enabled:
            schemas.append(llm_schema(tool, _handler(tool, client, transfer)))
    return schemas
