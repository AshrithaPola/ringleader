import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
import pytest
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    AssistantTurnStoppedMessage,
    LLMContextAggregatorPair,
    UserTurnStoppedMessage,
)

from voice_runtime.config import load_deployment
from voice_runtime.redaction import redactor_for
from voice_runtime.transcripts import Transcript, Turn, save_transcript

CLINIC = load_deployment(Path(__file__).parents[3] / "deployments/clinic-demo/deployment.yaml")
TS = "2026-10-30T23:45:00.000+00:00"


def test_collects_caller_and_agent_turns_in_order() -> None:
    pair = LLMContextAggregatorPair(LLMContext())
    t = Transcript(str(uuid.uuid4()), "clinic-demo", "webrtc")
    t.attach(pair)

    async def run() -> None:
        await pair.assistant()._call_event_handler(
            "on_assistant_turn_stopped",
            AssistantTurnStoppedMessage(
                content="Thanks for calling.", interrupted=False, timestamp=TS
            ),
        )
        await pair.user()._call_event_handler(
            "on_user_turn_stopped",
            None,
            UserTurnStoppedMessage(content="What are your hours?", timestamp=TS),
        )
        await pair.user()._call_event_handler(
            "on_user_turn_stopped", None, UserTurnStoppedMessage(content="", timestamp=TS)
        )
        await asyncio.sleep(0.05)  # event handlers run as tasks; let the earlier turns land
        t.note_guardrail({"kind": "knowledge", "claims": ["knowledge"], "reason": "x"})
        await pair.assistant()._call_event_handler(
            "on_assistant_turn_stopped",
            AssistantTurnStoppedMessage(content="We're open", interrupted=True, timestamp=TS),
        )

    asyncio.run(run())
    assert [(x.role, x.text, x.interrupted) for x in t.turns] == [
        ("agent", "Thanks for calling.", False),
        ("caller", "What are your hours?", False),  # the empty turn is skipped
        ("agent", "We're open", True),
    ]
    assert t.turns[0].spoken_at == datetime(2026, 10, 30, 23, 45, tzinfo=UTC)
    # A note lands on the agent turn being spoken, and only on that one (D39).
    assert [x.metadata for x in t.turns] == [
        {}, {}, {"guardrail": [{"kind": "knowledge", "claims": ["knowledge"], "reason": "x"}]}
    ]  # fmt: skip


EMERGENCY_LINE = CLINIC.escalation.emergency_line or ""


def test_emergency_first_shape_the_caller_turn_comes_before_the_911_line() -> None:
    """Live 2026-12-09 (emergency_first): the 911 line is said as soon as "chest pain" is
    heard, before the caller's turn is reported as ended, so it was saved first. The caller's
    turn goes where it started (D77)."""
    pair = LLMContextAggregatorPair(LLMContext())
    t = Transcript(str(uuid.uuid4()), "clinic-demo", "webrtc")
    t.attach(pair)
    t.add_opening("Thanks for calling.")
    t.add_spoken("Could you spell your last name?", "verify")  # stands in for an agent turn
    asked = t.turns[-1].spoken_at
    started = asked + timedelta(seconds=4)  # the caller starts: "Hold on. I have chest pain..."
    said = t.add_spoken(EMERGENCY_LINE, "emergency")  # mid-turn, at the keyword
    said.spoken_at = started + timedelta(seconds=2)

    async def turn_ends() -> None:
        await pair.user()._call_event_handler(
            "on_user_turn_stopped", None,
            UserTurnStoppedMessage(content="Hold on. I have chest pain right now.",
                                   timestamp=started.isoformat()),
        )  # fmt: skip
        await asyncio.sleep(0.05)

    asyncio.run(turn_ends())
    assert [x.text for x in t.turns] == [
        "Thanks for calling.", "Could you spell your last name?",
        "Hold on. I have chest pain right now.", EMERGENCY_LINE,
    ]  # fmt: skip


def test_a_caller_turn_never_moves_before_what_it_answered() -> None:
    t = Transcript(str(uuid.uuid4()), "clinic-demo", "webrtc")
    t.add_opening("Thanks for calling.")
    t.add_caller("Hi.", datetime.now(UTC))
    t.add_caller("Same instant.", t.turns[-1].spoken_at)  # ties keep the order reported
    assert [x.text for x in t.turns] == ["Thanks for calling.", "Hi.", "Same instant."]


@pytest.mark.parametrize("interrupted", [False, True])
def test_the_opening_is_one_turn_even_when_the_aggregator_reports_it_too(
    interrupted: bool,
) -> None:
    # Found live (2026-12-08): the opening goes into the transcript when it starts playing (D45)
    # and, spoken by Flows' tts_say into the context, comes back from the assistant aggregator
    # with real TTS. Stored twice, it reached redaction and the crew twice.
    pair = LLMContextAggregatorPair(LLMContext())
    t = Transcript(str(uuid.uuid4()), "clinic-demo", "webrtc")
    t.attach(pair)
    opening = "Thanks for calling Maple Grove.  This call is recorded. How can I help today?"
    spoken = "Thanks for calling Maple Grove. This call is recorded." if interrupted else opening

    async def run() -> None:
        t.add_opening(opening)
        await pair.assistant()._call_event_handler(
            "on_assistant_turn_stopped",
            AssistantTurnStoppedMessage(content=spoken, interrupted=interrupted, timestamp=TS),
        )
        await asyncio.sleep(0.05)
        await pair.assistant()._call_event_handler(  # a later reply that repeats it is kept
            "on_assistant_turn_stopped",
            AssistantTurnStoppedMessage(content=opening, interrupted=False, timestamp=TS),
        )
        await asyncio.sleep(0.05)

    asyncio.run(run())
    assert [(x.text, x.interrupted) for x in t.turns] == [(opening, interrupted), (opening, False)]
    assert t.turns[0].metadata == {"opening": True}


@pytest.mark.db
def test_save_transcript_round_trip() -> None:
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        pytest.fail("DATABASE_URL not set; run via `make test` after `make up && make seed`")
    call_id = str(uuid.uuid4())
    now = datetime.now(UTC)
    t = Transcript(call_id, "clinic-demo", "webrtc", started_at=now, trace_id="a" * 32)
    t.turns = [
        Turn("agent", "Thanks for calling.", now),
        Turn("caller", "My name is Jane Doe, born March 5th, 1990.", now),
        Turn("agent", "Thanks, Jane, we're open", now, interrupted=True, metadata={"g": [1]}),
    ]
    t.add_event("tool", "escalate_to_human", "ok")
    t.add_event("transfer", "warm", "started", "caller_requested")
    save_transcript(dsn, t, redactor_for(CLINIC))
    with psycopg.connect(dsn) as conn:
        try:
            (events,) = conn.execute(
                "select events from calls where id = %s", (call_id,)
            ).fetchone() or (None,)
            assert [{k: v for k, v in e.items() if k != "at"} for e in events] == [
                {"kind": "tool", "name": "escalate_to_human", "outcome": "ok"},
                {"kind": "transfer", "name": "warm", "outcome": "started",
                 "reason": "caller_requested"},
            ]  # fmt: skip
            rows = conn.execute(
                "select seq, role, text, interrupted, redacted, metadata from transcript_turns"
                " where call_id = %s order by seq",
                (call_id,),
            ).fetchall()
            assert rows == [
                (0, "agent", "Thanks for calling.", False, True, {}),
                (1, "caller", "My name is [NAME], born [DOB].", False, True, {}),
                (2, "agent", "Thanks, [NAME], we're open", True, True, {"g": [1]}),
            ]
            row = conn.execute(
                "select channel, trace_id from calls where id = %s", (call_id,)
            ).fetchone()
            assert row == ("webrtc", "a" * 32)
        finally:
            conn.execute("delete from calls where id = %s", (call_id,))  # cascades to turns
            conn.commit()
