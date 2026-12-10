"""The post-call workflow's steps (D37), each a Temporal activity, each safe to run twice.

    load_transcript  the call, its tool events, and a crew result already stored for the
                     current CREW_VERSION (an older version's result is redone)
    redact           the Presidio pass (D28) -> redacted_transcripts; returns the crew's input,
                     built only from text both passes have redacted
    run_crew         not here: the crew's own worker, in its own environment (D34)
    write_results    the crew's result -> call_analyses (upsert)
    load_warehouse   the call -> the deployment's warehouse sink (replace, D36)

Activities are synchronous (psycopg, spaCy, DuckDB) and run on the worker's thread pool. They
never log transcript text: error types only, as in the rest of the platform.
"""

import json
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

import psycopg
from pydantic import BaseModel, ValidationError
from temporalio import activity
from temporalio.exceptions import ApplicationError

from postcall.presidio_pass import PresidioPass
from postcall.run import deployments as repo_deployments
from postcall.warehouse import WarehouseSink, sink_for
from postcall.warehouse.tables import CallLoad, CallRow, GuardrailRow, ToolRow, TurnRow
from postcall_models import (
    CREW_VERSION,
    CallEnded,
    CallEvent,
    CrewInput,
    CrewResult,
    ToolEvent,
    Turn,
)
from voice_runtime.config import Deployment
from voice_runtime.gateway import catalog
from voice_runtime.redaction import Redactor, redactor_for


class LoadedCall(BaseModel):
    call: CallRow
    turns: int
    tool_events: list[ToolRow]
    # Stored by an earlier run for the current crew version: the crew is not paid for twice.
    # A result from another version is not reused, so a crew change reaches re-runs.
    existing: CrewResult | None


def _not_retryable(kind: str, message: str) -> ApplicationError:
    return ApplicationError(message, type=kind, non_retryable=True)


class PostCallActivities:
    def __init__(
        self,
        dsn: str,
        env: Mapping[str, str],
        deployments: Callable[[], dict[str, Deployment]] = repo_deployments,
        sinks: Callable[[Deployment, Mapping[str, str]], WarehouseSink] = sink_for,
        crew_version: str = CREW_VERSION,
    ) -> None:
        self.dsn = dsn
        self.crew_version = crew_version
        self.env = env
        self.deployments = deployments
        self.sinks = sinks
        self._passes: dict[str, PresidioPass] = {}

    def all(self) -> list[Callable[..., Any]]:
        return [self.load_transcript, self.redact, self.write_results, self.load_warehouse]

    def _deployment(self, customer_id: str) -> Deployment:
        d = self.deployments().get(customer_id)
        if d is None:
            raise _not_retryable("UnknownCustomer", f"no deployment for customer {customer_id!r}")
        return d

    def _connect(self) -> psycopg.Connection:
        return psycopg.connect(self.dsn, autocommit=True)

    @staticmethod
    def _call(conn: psycopg.Connection, call_id: str) -> CallRow:
        row = conn.execute(
            "select id::text, customer_id, channel, started_at, ended_at, trace_id"
            " from calls where id = %s",
            (call_id,),
        ).fetchone()
        if row is None:
            raise _not_retryable("CallNotFound", f"no call {call_id}")
        return CallRow(
            call_id=row[0], customer_id=row[1], channel=row[2], started_at=row[3],
            ended_at=row[4], trace_id=row[5],
        )  # fmt: skip

    @staticmethod
    def _tools(conn: psycopg.Connection, call_id: str) -> list[ToolRow]:
        rows = conn.execute(
            "select tool, outcome, created_at from tool_audit_log"
            " where call_id = %s order by created_at, id",
            (call_id,),
        ).fetchall()
        return [ToolRow(tool=r[0], outcome=r[1], at=r[2]) for r in rows]

    @staticmethod
    def _events(conn: psycopg.Connection, call_id: str) -> list[CallEvent]:
        """The runtime's call events (D76): tool results and transfers. One it can't read
        (a newer runtime's kind) is skipped, not the whole call."""
        row = conn.execute("select events from calls where id = %s", (call_id,)).fetchone()
        out = []
        for e in row[0] if row and isinstance(row[0], list) else []:
            try:
                out.append(CallEvent.model_validate(e))
            except ValidationError:
                activity.logger.warning("skipped an unreadable call event")
        return out

    @staticmethod
    def _guardrail(conn: psycopg.Connection, call_id: str) -> list[GuardrailRow]:
        """The guardrail events the runtime noted on each agent turn (categories only, D59)."""
        rows = conn.execute(
            "select seq, spoken_at, metadata -> 'guardrail' from transcript_turns"
            " where call_id = %s and metadata ? 'guardrail' order by seq",
            (call_id,),
        ).fetchall()
        return [
            GuardrailRow(turn_seq=seq, kind=str(e.get("kind")), reason=str(e.get("reason") or ""),
                         at=at)
            for seq, at, events in rows
            for e in (events if isinstance(events, list) else [])
            if isinstance(e, dict) and e.get("kind")
        ]  # fmt: skip

    @activity.defn(name="load_transcript")
    def load_transcript(self, ev: CallEnded) -> LoadedCall:
        with self._connect() as conn:
            call = self._call(conn, ev.call_id)
            self._deployment(call.customer_id)
            turns = conn.execute(
                "select count(*) from transcript_turns where call_id = %s and redacted",
                (ev.call_id,),
            ).fetchone()
            stored = conn.execute(
                "select result from call_analyses where call_id = %s and crew_version = %s",
                (ev.call_id, self.crew_version),
            ).fetchone()
            return LoadedCall(
                call=call,
                turns=int(turns[0]) if turns else 0,
                tool_events=self._tools(conn, ev.call_id),
                existing=CrewResult.model_validate(stored[0]) if stored else None,
            )

    @activity.defn(name="redact")
    def redact(self, ev: CallEnded) -> CrewInput:
        """Idempotent: turns already in redacted_transcripts are kept, not redone."""
        d = self._deployment(ev.customer_id)
        p = self._passes.setdefault(ev.customer_id, PresidioPass(d))
        with self._connect() as conn:
            self._call(conn, ev.call_id)
            todo = conn.execute(
                "select t.seq, t.role, t.text, t.spoken_at from transcript_turns t"
                " where t.call_id = %s and t.redacted and not exists ("
                "   select 1 from redacted_transcripts r where r.call_id = t.call_id"
                "   and r.seq = t.seq)"
                " order by t.seq",
                (ev.call_id,),
            ).fetchall()
            with conn.transaction():
                for seq, role, text, spoken_at in todo:
                    result = p.redact(text)
                    conn.execute(
                        "insert into redacted_transcripts"
                        " (call_id, seq, customer_id, role, text, found, redactor, spoken_at)"
                        " values (%s, %s, %s, %s, %s, %s, %s, %s)"
                        " on conflict (call_id, seq) do nothing",
                        (ev.call_id, seq, ev.customer_id, role, result.text,
                         json.dumps(result.found), p.version, spoken_at),
                    )  # fmt: skip
            # Only redacted_transcripts: text both passes have been over (D28, D34).
            turns = [
                Turn(seq=r[0], role=r[1], text=r[2])
                for r in conn.execute(
                    "select seq, role, text from redacted_transcripts"
                    " where call_id = %s order by seq",
                    (ev.call_id,),
                ).fetchall()
            ]
            tools = catalog()
            events = [
                ToolEvent(
                    tool=t.tool,
                    outcome=t.outcome,
                    at=t.at,
                    changes_records=bool(tools.get(t.tool, {}).get("changes_records")),
                    requires_verified_caller=bool(
                        tools.get(t.tool, {}).get("requires_verified_caller")
                    ),
                    backs_claims=list(tools.get(t.tool, {}).get("backs_claims") or []),
                )
                for t in self._tools(conn, ev.call_id)
            ]
            happened = self._events(conn, ev.call_id)
        return CrewInput.from_deployment(
            d.model_dump(mode="json", by_alias=True), ev.call_id, turns, events, happened
        )

    @activity.defn(name="write_results")
    def write_results(self, result: CrewResult) -> None:
        """Upsert. The result's text goes through the rule redactor once more first: the crew
        only ever saw redacted text, but a model can still write a number it made up."""
        d = self._deployment(result.customer_id)
        clean = scrub(result, redactor_for(d))
        with self._connect() as conn:
            conn.execute(
                "insert into call_analyses"
                " (call_id, customer_id, crew_version, result, qa_score, cost_usd, usage_source)"
                " values (%s, %s, %s, %s, %s, %s, %s)"
                " on conflict (call_id) do update set crew_version = excluded.crew_version,"
                "  result = excluded.result, qa_score = excluded.qa_score,"
                "  cost_usd = excluded.cost_usd, usage_source = excluded.usage_source,"
                "  updated_at = now()",
                (clean.call_id, clean.customer_id, clean.crew_version,
                 clean.model_dump_json(), clean.qa.score, clean.usage.usd, clean.usage.source),
            )  # fmt: skip

    @activity.defn(name="load_warehouse")
    def load_warehouse(self, ev: CallEnded) -> int:
        """Replaces the call's rows in the deployment's warehouse; returns rows written."""
        d = self._deployment(ev.customer_id)
        with self._connect() as conn:
            call = self._call(conn, ev.call_id)
            turns = [
                TurnRow(seq=r[0], role=r[1], text=r[2], spoken_at=r[3])
                for r in conn.execute(
                    "select seq, role, text, spoken_at from redacted_transcripts"
                    " where call_id = %s order by seq",
                    (ev.call_id,),
                ).fetchall()
            ]
            tools = self._tools(conn, ev.call_id)
            guardrail = self._guardrail(conn, ev.call_id)
            stored = conn.execute(
                "select result from call_analyses where call_id = %s", (ev.call_id,)
            ).fetchone()
        batch = CallLoad(
            call=call,
            turns=turns,
            tool_events=tools,
            guardrail_events=guardrail,
            result=CrewResult.model_validate(stored[0]) if stored else None,
            loaded_at=datetime.now(UTC),
        )
        self.sinks(d, self.env).load(batch)
        checks = len(batch.result.qa.checks) if batch.result else 0
        written = 1 + len(turns) + len(tools) + len(guardrail)
        return written + (3 + checks if batch.result else 0)


def scrub(result: CrewResult, redactor: Redactor) -> CrewResult:
    """Every free-text field of a crew result through the rule redactor."""
    data = result.model_dump(mode="json", exclude={"qa": {"score", "failed"}})
    paths: list[tuple[list[Any], str]] = []
    for key in ("intent", "outcome", "escalation_reason", "summary"):
        paths.append(([data["summary"]], key))
    for check in data["qa"]["checks"]:
        paths.append(([check], "evidence"))
    for key in ("subject", "body"):
        paths.append(([data["followup"]], key))
    texts = [holder[0][key] for holder, key in paths if holder[0][key]]
    cleaned = iter(t for t, _ in redactor.redact_call(texts))
    for holder, key in paths:
        if holder[0][key]:
            holder[0][key] = next(cleaned)
    return CrewResult.model_validate(data)
