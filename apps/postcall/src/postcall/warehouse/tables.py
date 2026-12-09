"""The warehouse's tables, once, for both sinks (D36).

RAW holds the call as it happened, after both redaction passes: the call, its redacted turns and
its tool events. CURATED holds what the crew made of it: summary, QA score, one row per checklist
result, and the follow-up draft. The Snowflake DDL in infra/snowflake/ must declare exactly these
columns (a test parses it and compares).

Columns added later are added to an existing table too (LocalWarehouse.ensure_schema; for
Snowflake, the `alter table ... add column if not exists` lines in 01_tables.sql).

Every row carries call_id and customer_id. A load replaces a call's rows in every table inside one
transaction, so loading the same call twice never duplicates anything.
"""

import json
from datetime import datetime
from typing import Literal

from pydantic import BaseModel

from postcall_models import CrewResult

Kind = Literal["text", "int", "float", "bool", "ts"]

TABLES: dict[str, list[tuple[str, Kind]]] = {
    "RAW.CALLS": [
        ("CALL_ID", "text"), ("CUSTOMER_ID", "text"), ("CHANNEL", "text"),
        ("STARTED_AT", "ts"), ("ENDED_AT", "ts"), ("DURATION_S", "int"),
        ("TRACE_ID", "text"), ("LOADED_AT", "ts"),
    ],
    "RAW.TRANSCRIPT_TURNS": [
        ("CALL_ID", "text"), ("CUSTOMER_ID", "text"), ("SEQ", "int"), ("ROLE", "text"),
        ("TEXT", "text"), ("SPOKEN_AT", "ts"),
    ],
    "RAW.TOOL_EVENTS": [
        ("CALL_ID", "text"), ("CUSTOMER_ID", "text"), ("SEQ", "int"), ("TOOL", "text"),
        ("OUTCOME", "text"), ("CALLED_AT", "ts"),
    ],
    # What the output guardrail changed in Ava's replies (D39, D68, D70): one row per event,
    # its kind ("action", "reasoning_leak", ...) and reason, never the words.
    "RAW.GUARDRAIL_EVENTS": [
        ("CALL_ID", "text"), ("CUSTOMER_ID", "text"), ("SEQ", "int"), ("TURN_SEQ", "int"),
        ("KIND", "text"), ("REASON", "text"), ("SPOKEN_AT", "ts"),
    ],
    "CURATED.CALL_SUMMARIES": [
        ("CALL_ID", "text"), ("CUSTOMER_ID", "text"), ("CREW_VERSION", "text"),
        ("INTENT", "text"), ("OUTCOME", "text"), ("RESOLVED", "bool"),
        ("ESCALATION_REASON", "text"), ("SENTIMENT", "text"), ("SUMMARY", "text"),
        ("LLM_MODEL", "text"), ("INPUT_TOKENS", "int"), ("OUTPUT_TOKENS", "int"),
        ("COST_USD", "float"), ("USAGE_SOURCE", "text"), ("ANALYZED_AT", "ts"),
        # The summary or follow-up stating a change no successful tool made (D56), as a JSON
        # list of flags ("summary.outcome says booked, but ..."): field and claim names only.
        ("CONTRADICTIONS", "text"),
    ],
    "CURATED.QA_SCORES": [
        ("CALL_ID", "text"), ("CUSTOMER_ID", "text"), ("CREW_VERSION", "text"),
        ("SCORE", "float"), ("CHECKS_APPLICABLE", "int"), ("CHECKS_FAILED", "int"),
        ("ANALYZED_AT", "ts"),
    ],
    "CURATED.QA_CHECKS": [
        ("CALL_ID", "text"), ("CUSTOMER_ID", "text"), ("POSITION", "int"),
        ("CHECK_ID", "text"), ("RESULT", "text"), ("EVIDENCE", "text"),
    ],
    "CURATED.FOLLOWUP_DRAFTS": [
        ("CALL_ID", "text"), ("CUSTOMER_ID", "text"), ("CHANNEL", "text"),
        ("SUBJECT", "text"), ("BODY", "text"), ("STATUS", "text"),
    ],
}  # fmt: skip


class CallRow(BaseModel):
    call_id: str
    customer_id: str
    channel: str
    started_at: datetime
    ended_at: datetime
    trace_id: str | None


class TurnRow(BaseModel):
    seq: int
    role: Literal["caller", "agent"]
    text: str  # after both redaction passes
    spoken_at: datetime


class ToolRow(BaseModel):
    tool: str
    outcome: str
    at: datetime


class GuardrailRow(BaseModel):
    turn_seq: int
    kind: str
    reason: str
    at: datetime


class CallLoad(BaseModel):
    """Everything the warehouse gets for one call. Only redacted text; `result` is None when the
    crew hasn't run (the raw rows still load, the curated ones are left empty)."""

    call: CallRow
    turns: list[TurnRow]
    tool_events: list[ToolRow]
    guardrail_events: list[GuardrailRow] = []
    result: CrewResult | None
    loaded_at: datetime


Row = tuple[object, ...]


def rows(load: CallLoad) -> dict[str, list[Row]]:
    """The load as rows per table, in TABLES' column order."""
    c, r = load.call, load.result
    ids = (c.call_id, c.customer_id)
    out: dict[str, list[Row]] = {
        "RAW.CALLS": [
            (*ids, c.channel, c.started_at, c.ended_at,
             round((c.ended_at - c.started_at).total_seconds()), c.trace_id, load.loaded_at)
        ],
        "RAW.TRANSCRIPT_TURNS": [(*ids, t.seq, t.role, t.text, t.spoken_at) for t in load.turns],
        "RAW.TOOL_EVENTS": [
            (*ids, i, e.tool, e.outcome, e.at) for i, e in enumerate(load.tool_events)
        ],
        "RAW.GUARDRAIL_EVENTS": [
            (*ids, i, g.turn_seq, g.kind, g.reason, g.at)
            for i, g in enumerate(load.guardrail_events)
        ],
        "CURATED.CALL_SUMMARIES": [],
        "CURATED.QA_SCORES": [],
        "CURATED.QA_CHECKS": [],
        "CURATED.FOLLOWUP_DRAFTS": [],
    }  # fmt: skip
    if r is not None:
        s, q, u, f = r.summary, r.qa, r.usage, r.followup
        out["CURATED.CALL_SUMMARIES"] = [
            (*ids, r.crew_version, s.intent, s.outcome, s.resolved, s.escalation_reason,
             s.sentiment, s.summary, u.model, u.input_tokens, u.output_tokens, u.usd, u.source,
             load.loaded_at, json.dumps(r.grounding.contradictions))
        ]  # fmt: skip
        applicable = sum(ch.result != "n/a" for ch in q.checks)
        out["CURATED.QA_SCORES"] = [
            (*ids, r.crew_version, q.score, applicable, len(q.failed), load.loaded_at)
        ]
        out["CURATED.QA_CHECKS"] = [
            (*ids, i, ch.id, ch.result, ch.evidence) for i, ch in enumerate(q.checks)
        ]  # in checklist order (QAScore.against)
        out["CURATED.FOLLOWUP_DRAFTS"] = [(*ids, f.channel, f.subject, f.body, "draft")]
    return out


def insert_sql(table: str, placeholder: str) -> str:
    cols = [name for name, _ in TABLES[table]]
    return (
        f"insert into {table} ({', '.join(cols)}) values ({', '.join([placeholder] * len(cols))})"
    )


def delete_sql(table: str, placeholder: str) -> str:
    return f"delete from {table} where CALL_ID = {placeholder}"
