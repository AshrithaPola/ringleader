"""The local warehouse: one DuckDB file with the same RAW and CURATED tables as Snowflake (D36).

DuckDB lets one process write a file, or many read it, not both at once. So every operation
opens the file, does its work and closes it, and a connection that finds the file locked retries
for a few seconds. The worker's writes take milliseconds; the dashboard's reads wait them out.
"""

import json
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import duckdb

from postcall.warehouse.tables import TABLES, CallLoad, delete_sql, insert_sql, rows

DUCK_TYPES = {"text": "VARCHAR", "int": "BIGINT", "float": "DOUBLE", "bool": "BOOLEAN",
              "ts": "TIMESTAMPTZ"}  # fmt: skip
LOCK_RETRY_S = 5.0


class LocalWarehouse:
    def __init__(self, path: Path) -> None:
        self.path = path

    @contextmanager
    def _connect(self, read_only: bool = False) -> Iterator[duckdb.DuckDBPyConnection]:
        deadline = time.monotonic() + LOCK_RETRY_S
        while True:
            try:
                conn = duckdb.connect(str(self.path), read_only=read_only)
                break
            except duckdb.IOException:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.05)
        try:
            conn.execute("set TimeZone = 'UTC'")
            yield conn
        finally:
            conn.close()

    def ensure_schema(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            for schema in sorted({t.split(".")[0] for t in TABLES}):
                # Identifiers from the TABLES constant, never from input.
                conn.execute(f"create schema if not exists {schema}")  # nosemgrep
            for table, cols in TABLES.items():
                body = ", ".join(f"{name} {DUCK_TYPES[kind]}" for name, kind in cols)
                conn.execute(f"create table if not exists {table} ({body})")  # nosemgrep
                for name, kind in cols:  # a file made before a column was added gets it
                    # Identifiers from the TABLES constant, never from input.
                    add = f"alter table {table} add column if not exists {name} {DUCK_TYPES[kind]}"
                    conn.execute(add)  # nosemgrep

    def load(self, batch: CallLoad) -> None:
        self.ensure_schema()
        with self._connect() as conn:
            conn.execute("begin transaction")
            try:
                for table, data in rows(batch).items():
                    conn.execute(delete_sql(table, "?"), [batch.call.call_id])
                    if data:
                        conn.executemany(insert_sql(table, "?"), [list(r) for r in data])
                conn.execute("commit")
            except BaseException:
                conn.execute("rollback")
                raise

    # --- Reads, for the dashboard's API (D36) -------------------------------------------

    def _query(self, sql: str, params: list[Any] | None = None) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        with self._connect(read_only=True) as conn:
            try:
                cur = conn.execute(sql, params or [])
            except duckdb.CatalogException:  # the file exists but nothing was loaded yet
                return []
            names = [d[0].lower() for d in cur.description]
            return [dict(zip(names, r, strict=True)) for r in cur.fetchall()]

    def count(self, table: str) -> int:
        if table not in TABLES:
            raise KeyError(table)
        return int(self._query(f"select count(*) as n from {table}")[0]["n"])

    def call_analysis(self, call_id: str) -> dict[str, Any] | None:
        """A call's summary, QA score with each check, and follow-up draft; None if not loaded
        or not analysed yet."""
        summary = self._query("select * from CURATED.CALL_SUMMARIES where CALL_ID = ?", [call_id])
        if not summary:
            return None
        score = self._query("select * from CURATED.QA_SCORES where CALL_ID = ?", [call_id])
        checks = self._query(
            "select CHECK_ID, RESULT, EVIDENCE from CURATED.QA_CHECKS where CALL_ID = ?"
            " order by POSITION",
            [call_id],
        )
        draft = self._query(
            "select CHANNEL, SUBJECT, BODY, STATUS from CURATED.FOLLOWUP_DRAFTS where CALL_ID = ?",
            [call_id],
        )
        found = summary[0]
        found["contradictions"] = json.loads(found.get("contradictions") or "[]")
        return {
            "summary": found,
            "guardrail": self.guardrail_counts(call_id),
            "qa": {**(score[0] if score else {}), "checks": checks},
            "followup": draft[0] if draft else None,
        }

    def guardrail_counts(self, call_id: str) -> dict[str, int]:
        """A call's output guardrail events by kind (D70)."""
        found = self._query(
            "select KIND, count(*) as n from RAW.GUARDRAIL_EVENTS where CALL_ID = ?"
            " group by KIND order by KIND",
            [call_id],
        )
        return {r["kind"]: int(r["n"]) for r in found}

    def guardrail_by_customer(self) -> list[dict[str, Any]]:
        """Per customer and kind: guardrail events, and the calls they happened in (D70)."""
        return self._query(
            """
            select CUSTOMER_ID, KIND, count(*) as events, count(distinct CALL_ID) as calls
              from RAW.GUARDRAIL_EVENTS
             group by CUSTOMER_ID, KIND
             order by CUSTOMER_ID, events desc, KIND
            """
        )

    def call_counts(self) -> list[dict[str, Any]]:
        """Per customer: calls loaded, analysed or not (the base for guardrail rates)."""
        return self._query(
            "select CUSTOMER_ID, count(*) as calls from RAW.CALLS group by CUSTOMER_ID"
        )

    def contradiction_counts(self) -> list[dict[str, Any]]:
        """Per customer: analysed calls, and calls whose summary or follow-up claims a change
        no successful tool made (D56). Results stored before the column existed count as none."""
        return self._query(
            """
            select CUSTOMER_ID, count(*) as analysed,
                   count(*) filter (where coalesce(CONTRADICTIONS, '[]') != '[]') as contradicted
              from CURATED.CALL_SUMMARIES
             group by CUSTOMER_ID
             order by CUSTOMER_ID
            """
        )

    def qa_overview(self) -> list[dict[str, Any]]:
        """Fail rate per checklist item, per customer (n/a doesn't count as applicable)."""
        return self._query(
            """
            select CUSTOMER_ID, CHECK_ID,
                   count(*) filter (where RESULT != 'n/a') as applicable,
                   count(*) filter (where RESULT = 'fail') as failed,
                   count(*) filter (where RESULT = 'n/a') as not_applicable,
                   round(count(*) filter (where RESULT = 'fail')
                         / nullif(count(*) filter (where RESULT != 'n/a'), 0), 4) as fail_rate
              from CURATED.QA_CHECKS
             group by CUSTOMER_ID, CHECK_ID
             order by CUSTOMER_ID, fail_rate desc nulls last, CHECK_ID
            """
        )
