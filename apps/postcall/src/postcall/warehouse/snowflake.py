"""The Snowflake sink (D36): key-pair auth, one transaction per call. Tested with mocks only.

The account is set up once from infra/snowflake/ (role, warehouse, database, RAW and CURATED
schemas, tables, the loader user with its public key); this class only loads rows. Settings:

    SNOWFLAKE_ACCOUNT                  e.g. myorg-myaccount (secret-ish: from the environment)
    SNOWFLAKE_USER                     the loader user, e.g. RINGLEADER_LOADER
    SNOWFLAKE_PRIVATE_KEY_PATH         path to its PKCS#8 private key (.p8)
    SNOWFLAKE_PRIVATE_KEY_PASSPHRASE   if the key is encrypted (recommended)

Database, warehouse and role are not secrets, so they live in deployment.yaml.
"""

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from postcall.warehouse.tables import TABLES, CallLoad, delete_sql, insert_sql, rows
from voice_runtime.config.models import SnowflakeWarehouseConfig

SETTINGS = ("SNOWFLAKE_ACCOUNT", "SNOWFLAKE_USER", "SNOWFLAKE_PRIVATE_KEY_PATH")


def _connector() -> Callable[..., Any]:
    import snowflake.connector

    return snowflake.connector.connect


@dataclass
class SnowflakeWarehouse:
    account: str
    user: str
    private_key_path: str
    database: str
    warehouse: str
    role: str
    passphrase: str | None = None
    connect: Callable[..., Any] = field(default_factory=_connector, repr=False)

    @classmethod
    def from_env(
        cls, cfg: SnowflakeWarehouseConfig, env: Mapping[str, str]
    ) -> "SnowflakeWarehouse":
        missing = [k for k in SETTINGS if not env.get(k)]
        if missing:
            raise ValueError(f"snowflake sink: missing settings {', '.join(missing)}")
        return cls(
            account=env["SNOWFLAKE_ACCOUNT"],
            user=env["SNOWFLAKE_USER"],
            private_key_path=env["SNOWFLAKE_PRIVATE_KEY_PATH"],
            passphrase=env.get("SNOWFLAKE_PRIVATE_KEY_PASSPHRASE") or None,
            database=cfg.database,
            warehouse=cfg.warehouse,
            role=cfg.role,
        )

    def connect_args(self) -> dict[str, Any]:
        args: dict[str, Any] = {
            "account": self.account,
            "user": self.user,
            "authenticator": "SNOWFLAKE_JWT",
            "private_key_file": self.private_key_path,
            "database": self.database,
            "warehouse": self.warehouse,
            "role": self.role,
            "application": "ringleader-postcall",
            "autocommit": False,
            "client_session_keep_alive": False,
        }
        if self.passphrase:
            args["private_key_password"] = self.passphrase
        return args

    @contextmanager
    def _session(self) -> Iterator[Any]:
        conn = self.connect(**self.connect_args())
        try:
            yield conn
        finally:
            conn.close()

    def ensure_schema(self) -> None:
        """The DDL is applied once by an admin (infra/snowflake/); the loader role can't create
        tables. This checks that the session works and each table has every column (a column
        added since the DDL was applied fails here, not halfway through a load)."""
        with self._session() as conn, conn.cursor() as cur:
            for table, cols in TABLES.items():
                # Names from the TABLES constant, never from input.
                names = ", ".join(name for name, _ in cols)
                cur.execute(f"select {names} from {table} limit 0")  # nosemgrep

    def load(self, batch: CallLoad) -> None:
        with self._session() as conn:
            try:
                with conn.cursor() as cur:
                    cur.execute("begin")
                    for table, data in rows(batch).items():
                        cur.execute(delete_sql(table, "%s"), (batch.call.call_id,))
                        if data:
                            cur.executemany(insert_sql(table, "%s"), data)
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
