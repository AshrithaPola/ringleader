"""Client for the tool gateway (apps/tool-gateway): one per call, carrying that call's id.

Requests and responses are checked against models generated from the same schema the gateway
uses (packages/tool-schema), so a contract change that one side missed fails loudly here.
"""

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any

import httpx
from loguru import logger
from opentelemetry import propagate
from pydantic import BaseModel, ValidationError

from voice_runtime import gateway_models
from voice_runtime.config import Deployment
from voice_runtime.phone import SettingsError

SCHEMA_PATH = Path(__file__).resolve().parents[4] / "packages/tool-schema/tools.schema.json"
TIMEOUT_S = 3.0  # a tool runs in the middle of a turn; the caller is waiting
RETRYABLE = {502, 503, 504}


@cache
def contract() -> dict[str, Any]:
    schema: dict[str, Any] = json.loads(SCHEMA_PATH.read_text())
    return schema


def catalog() -> dict[str, dict[str, Any]]:
    tools: dict[str, dict[str, Any]] = contract()["x-tools"]
    return tools


def _model(name: str) -> type[BaseModel]:
    model: type[BaseModel] = getattr(gateway_models, name)
    return model


@dataclass(frozen=True)
class GatewaySettings:
    url: str
    token: str = field(repr=False)

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "GatewaySettings":
        names = ("TOOL_GATEWAY_URL", "TOOL_GATEWAY_TOKEN")
        missing = [n for n in names if not env.get(n, "").strip()]
        if missing:
            raise SettingsError(f"missing settings: {', '.join(missing)}")
        return cls(env["TOOL_GATEWAY_URL"].strip().rstrip("/"), env["TOOL_GATEWAY_TOKEN"].strip())


def hold_seconds(d: Deployment) -> float | None:
    """How long a write may wait for approval at the gateway: assisted deployments only (D46)."""
    if d.rollout_mode != "assisted":
        return None
    return float(d.rollout_approval_timeout_s or 45)


class ToolError(Exception):
    """The gateway refused (a ToolError body). Safe to tell the LLM: messages hold no PHI."""

    def __init__(self, code: str, message: str, alternatives: list[dict[str, Any]] | None = None):
        super().__init__(f"{code}: {message}")
        self.code, self.message, self.alternatives = code, message, alternatives


class GatewayUnavailable(Exception):
    pass


class GatewayClient:
    def __init__(
        self,
        settings: GatewaySettings,
        call_id: str,
        *,
        http: httpx.AsyncClient | None = None,
        retries: int = 1,
        deployment_id: str = "unknown",
        hold_s: float | None = None,
    ) -> None:
        self.call_id = call_id
        self.deployment_id = deployment_id  # metric label only
        # Staged rollout, assisted (D46): a write waits up to this long for an operator at the
        # gateway, so its request may take that long plus the usual allowance.
        self.hold_s = hold_s
        self._settings = settings
        self._retries = retries
        self._http = http or httpx.AsyncClient(timeout=TIMEOUT_S)
        self._owns_http = http is None

    async def call(self, tool: str, args: Mapping[str, Any]) -> dict[str, Any]:
        """Run a tool. Raises pydantic.ValidationError (bad args), ToolError, GatewayUnavailable.

        Retries a dropped connection or a 502/503/504 with the identical body, so a change carries
        the same idempotency key and can't happen twice.
        """
        entry = catalog()[tool]
        body = (
            _model(entry["request"])
            .model_validate(dict(args))
            .model_dump(mode="json", exclude_none=True)
        )
        headers = {
            "Authorization": f"Bearer {self._settings.token}",
            "X-Call-Id": self.call_id,
        }
        propagate.inject(headers)  # traceparent: the gateway's span joins this call's trace
        url = f"{self._settings.url}/tools/{tool}"
        held = bool(self.hold_s) and entry["changes_records"]
        timeout = httpx.Timeout(TIMEOUT_S + self.hold_s) if held and self.hold_s else None
        for attempt in range(self._retries + 1):
            try:
                if timeout is not None:
                    response = await self._http.post(
                        url, json=body, headers=headers, timeout=timeout
                    )
                else:
                    response = await self._http.post(url, json=body, headers=headers)
            except httpx.TransportError as e:
                logger.warning("tool gateway unreachable", tool=tool, error=type(e).__name__)
                if attempt < self._retries:
                    continue
                raise GatewayUnavailable(type(e).__name__) from e
            if response.status_code in RETRYABLE and attempt < self._retries:
                continue
            # A body that breaks the contract means the two sides disagree: not the caller's fault.
            try:
                if response.status_code == 200:
                    parsed = _model(entry["response"]).model_validate(response.json())
                    result: dict[str, Any] = parsed.model_dump(mode="json", exclude_none=True)
                    return result
                err = gateway_models.ToolError.model_validate(response.json())
            except (ValidationError, ValueError) as e:
                logger.error(
                    "tool gateway broke the contract", tool=tool, status=response.status_code
                )
                raise GatewayUnavailable(f"HTTP {response.status_code}") from e
            alternatives = (
                [a.model_dump(mode="json") for a in err.alternatives] if err.alternatives else None
            )
            raise ToolError(err.error, err.message, alternatives)
        raise GatewayUnavailable("retries exhausted")  # unreachable: the loop returns or raises

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()
