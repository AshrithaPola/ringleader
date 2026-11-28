"""The dashboard's warehouse API (D38): read-only views of the local warehouse (DuckDB, D36).

    make warehouse-api     # http://127.0.0.1:8200, behind the dashboard's dev proxy

Same rules as the gateway's admin API (D30): bearer ADMIN_TOKEN, read-only, and nothing but
what the warehouse holds, which is redacted by both passes. It reads through LocalWarehouse,
so it waits out the worker's brief write locks instead of failing.

    GET /warehouse/calls/{call_id}   summary, QA score with each check, follow-up draft
    GET /warehouse/qa                fail rate per checklist item, per customer, with the
                                     checklist text from each deployment.yaml
"""

import hmac
import os
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException

from postcall.run import deployments as repo_deployments
from postcall.warehouse import DEFAULT_PATH
from postcall.warehouse.local import LocalWarehouse
from voice_runtime.config import Deployment

MIN_TOKEN = 32


def create_app(
    warehouse: LocalWarehouse,
    token: str,
    deployments: Callable[[], dict[str, Deployment]] = repo_deployments,
) -> FastAPI:
    if len(token) < MIN_TOKEN:
        raise ValueError(f"ADMIN_TOKEN must be at least {MIN_TOKEN} characters")
    app = FastAPI(title="Ring Leader warehouse API", docs_url=None, redoc_url=None)

    def admin(authorization: Annotated[str, Header()] = "") -> None:
        given = authorization.removeprefix("Bearer ")
        if not hmac.compare_digest(given.encode(), token.encode()):
            raise HTTPException(401, "Missing or wrong admin token.")

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/warehouse/calls/{call_id}", dependencies=[Depends(admin)])
    def call(call_id: str) -> dict[str, Any]:
        found = warehouse.call_analysis(call_id)
        if found is None:
            raise HTTPException(404, "Not analysed yet, or not in the local warehouse.")
        d = deployments().get(found["summary"]["customer_id"])
        checks = {c.id: c.check for c in d.post_call.qa_checklist} if d else {}
        for c in found["qa"]["checks"]:
            c["check"] = checks.get(c["check_id"])
        return found

    @app.get("/warehouse/qa", dependencies=[Depends(admin)])
    def qa() -> list[dict[str, Any]]:
        rows = warehouse.qa_overview()
        by_customer: dict[str, dict[str, Any]] = {}
        for d in deployments().values():
            by_customer[d.customer.id] = {
                "customer_id": d.customer.id,
                "name": d.customer.name,
                "calls": 0,
                "checks": [
                    {"check_id": c.id, "check": c.check, "applicable": 0, "failed": 0,
                     "not_applicable": 0, "fail_rate": None}
                    for c in d.post_call.qa_checklist
                ],
            }  # fmt: skip
        for r in rows:
            entry = by_customer.get(r["customer_id"])
            if entry is None:
                continue  # a customer no longer deployed here
            target = next((c for c in entry["checks"] if c["check_id"] == r["check_id"]), None)
            if target is None:  # an item since removed from the checklist: still show it
                target = {"check_id": r["check_id"], "check": None}
                entry["checks"].append(target)
            target.update(
                {k: r[k] for k in ("applicable", "failed", "not_applicable", "fail_rate")}
            )
        for entry in by_customer.values():
            entry["calls"] = max(
                (c["applicable"] + c["not_applicable"] for c in entry["checks"]), default=0
            )
        return list(by_customer.values())

    return app


def app_from_env(env: Mapping[str, str]) -> FastAPI:
    token = env.get("ADMIN_TOKEN") or "local-dev-only-admin-token-0123456789abcdef"
    return create_app(LocalWarehouse(Path(env.get("WAREHOUSE_PATH") or DEFAULT_PATH)), token)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app_from_env(os.environ),
        host="127.0.0.1",
        port=int(os.environ.get("WAREHOUSE_API_PORT", "8200")),
    )
