"""Collect a call's transcript and save it to Postgres when the call ends.

Saving happens once, after the caller hangs up, so the database is never on the latency path
and a database outage never reaches the caller. Every turn is redacted before it is written.
"""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

import psycopg
from pipecat.processors.aggregators.llm_response_universal import (
    AssistantTurnStoppedMessage,
    LLMContextAggregatorPair,
    UserTurnStoppedMessage,
)
from psycopg.types.json import Jsonb

from voice_runtime.compliance import ComplianceRecord
from voice_runtime.redaction import Redactor


@dataclass
class Turn:
    role: Literal["caller", "agent"]
    text: str
    spoken_at: datetime
    interrupted: bool = False
    # Ids and categories only, never text: guardrail rewrites (D39), cited knowledge chunks.
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class Transcript:
    call_id: str
    customer_id: str
    channel: Literal["webrtc", "phone"]
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    turns: list[Turn] = field(default_factory=list)
    trace_id: str | None = None  # the call's trace (D27), for the dashboard's link (D30)
    compliance: ComplianceRecord | None = None  # the opening's disclosures (D45)
    # Tool results and transfers as the runtime saw them (D76), for the post-call crew.
    events: list[dict[str, Any]] = field(default_factory=list)
    # Metadata for the agent turn being spoken; attached when that turn ends.
    _pending: dict[str, list[Any]] = field(default_factory=dict)
    _opening_echoed: bool = False

    def note(self, key: str, value: Any) -> None:
        """Attach `value` (no PHI) to the agent turn in progress, under `key`."""
        self._pending.setdefault(key, []).append(value)

    def add_caller(self, text: str, started_at: datetime) -> Turn:
        """A caller turn, placed by when it started (D77). It is reported when it ends, so a
        line the runtime said in between (the 911 line, said as soon as "chest pain" was heard)
        would otherwise come first in the saved transcript and in what the crew reads."""
        turn = Turn("caller", text, started_at)
        at = len(self.turns)
        while at > 0 and self.turns[at - 1].spoken_at > started_at:
            at -= 1
        self.turns.insert(at, turn)
        return turn

    def add_opening(self, text: str) -> Turn:
        """The opening (greeting and disclosures, D45) as the call's first agent turn: it is
        spoken by the flow directly, so the aggregators never see it."""
        turn = Turn("agent", text, datetime.now(UTC), metadata={"opening": True})
        self.turns.append(turn)
        return turn

    def add_spoken(self, text: str, kind: str) -> Turn:
        """A line the flow speaks straight to TTS (the assisted hold line, D46), which the
        aggregators never see either: an agent turn marked metadata[kind]."""
        turn = Turn("agent", text, datetime.now(UTC), metadata={kind: True})
        self.turns.append(turn)
        return turn

    def add_event(self, kind: str, name: str, outcome: str, reason: str | None = None) -> None:
        """A tool result or a transfer (D76), for the whole call: not per turn, as a transfer
        after the last agent turn would have no turn to attach to. No PHI: names only."""
        event = {"kind": kind, "name": name, "outcome": outcome,
                 "at": datetime.now(UTC).isoformat()}  # fmt: skip
        if reason:
            event["reason"] = reason
        self.events.append(event)

    def note_guardrail(self, event: dict[str, Any]) -> None:
        self.note("guardrail", event)

    def _is_opening_echo(self, content: str) -> bool:
        """The opening, already a turn (add_opening), reported again by the assistant
        aggregator: Flows speaks it into the context, and real TTS sends its text back. Only
        the turn right after the opening, and only the opening's text (or the part spoken
        before an interruption)."""
        last = self.turns[-1] if self.turns else None
        if self._opening_echoed or not last or not last.metadata.get("opening"):
            return False
        return _words(last.text).startswith(_words(content))

    def attach(self, aggregators: LLMContextAggregatorPair) -> None:
        async def caller(_agg: Any, _strategy: Any, msg: UserTurnStoppedMessage) -> None:
            if msg.content:
                self.add_caller(msg.content, _when(msg.timestamp))

        async def agent(_agg: Any, msg: AssistantTurnStoppedMessage) -> None:
            if msg.content and self._is_opening_echo(msg.content):
                self._opening_echoed = True
                self.turns[-1].interrupted |= msg.interrupted
                return
            if msg.content:
                meta, self._pending = dict(self._pending), {}
                self.turns.append(
                    Turn("agent", msg.content, _when(msg.timestamp), msg.interrupted, meta)
                )

        aggregators.user().add_event_handler("on_user_turn_stopped", caller)
        aggregators.assistant().add_event_handler("on_assistant_turn_stopped", agent)


def _words(text: str) -> str:
    return " ".join(text.split())


def _when(iso: str) -> datetime:
    return datetime.fromisoformat(iso) if iso else datetime.now(UTC)


def save_transcript(dsn: str, t: Transcript, redactor: Redactor) -> None:
    """Blocking; call via asyncio.to_thread. (psycopg async can't run on Windows' Proactor loop.)

    The whole call is redacted together, so a name learned in one turn is removed from all.
    """
    rows = []
    redacted_turns = redactor.redact_call([turn.text for turn in t.turns])
    for seq, (turn, (text, redacted)) in enumerate(zip(t.turns, redacted_turns, strict=True)):
        rows.append(
            (
                t.customer_id,
                t.call_id,
                seq,
                turn.role,
                text,
                turn.interrupted,
                redacted,
                turn.spoken_at,
                Jsonb(turn.metadata),
            )
        )
    with psycopg.connect(dsn) as conn, conn.transaction():
        compliance = Jsonb(t.compliance.as_json() if t.compliance else {})
        conn.execute(
            "insert into calls (id, customer_id, channel, started_at, ended_at, trace_id,"
            " compliance, events) values (%s, %s, %s, %s, %s, %s, %s, %s)",
            (
                t.call_id,
                t.customer_id,
                t.channel,
                t.started_at,
                datetime.now(UTC),
                t.trace_id,
                compliance,
                Jsonb(t.events),
            ),
        )
        with conn.cursor() as cur:
            cur.executemany(
                "insert into transcript_turns"
                " (customer_id, call_id, seq, role, text, interrupted, redacted, spoken_at,"
                " metadata) values (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                rows,
            )
