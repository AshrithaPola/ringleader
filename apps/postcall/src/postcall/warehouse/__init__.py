"""Where finished calls go (D36): one interface, two sinks, chosen per deployment.

- LocalWarehouse: a DuckDB file, for dev and CI (and what the dashboard reads).
- SnowflakeWarehouse: snowflake-connector-python with key-pair auth. Tested with mocks only;
  not yet verified against a real account.

`post_call.warehouse.sink` in deployment.yaml picks one; secrets come from the environment.
"""

from collections.abc import Mapping
from pathlib import Path
from typing import Protocol

from postcall.warehouse.tables import TABLES, CallLoad
from voice_runtime.config import Deployment
from voice_runtime.config.models import SnowflakeWarehouseConfig

REPO = Path(__file__).resolve().parents[5]
DEFAULT_PATH = REPO / "data" / "warehouse.duckdb"


class WarehouseSink(Protocol):
    def ensure_schema(self) -> None:
        """Create the schemas and tables if they don't exist (DuckDB; Snowflake is set up once
        from infra/snowflake/, so this only checks it can connect)."""

    def load(self, batch: CallLoad) -> None:
        """Replace this call's rows in every table, in one transaction. Idempotent."""


def sink_for(deployment: Deployment, env: Mapping[str, str]) -> WarehouseSink:
    cfg = deployment.post_call.warehouse
    if isinstance(cfg, SnowflakeWarehouseConfig):
        from postcall.warehouse.snowflake import SnowflakeWarehouse

        return SnowflakeWarehouse.from_env(cfg, env)
    from postcall.warehouse.local import LocalWarehouse

    return LocalWarehouse(Path(env.get("WAREHOUSE_PATH") or DEFAULT_PATH))


__all__ = ["TABLES", "CallLoad", "WarehouseSink", "sink_for"]
