"""The workflow's real activities against Postgres and DuckDB (D37), on Temporal's test server.

Only the crew is faked here (it lives in its own environment, D34). Checks: the crew sees only
text both redaction passes have been over; re-running steps or whole workflows never duplicates
a row anywhere; a step failing midway resumes without re-running the crew.
"""

import os
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
import pytest_asyncio
from cryptography.exceptions import InvalidTag
from psycopg.types.json import Jsonb
from temporalio import activity
from temporalio.api.common.v1 import Payload
from temporalio.client import WorkflowFailureError
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from postcall.activities import PostCallActivities, scrub
from postcall.warehouse import TABLES
from postcall.warehouse.local import LocalWarehouse
from postcall.workflow import PostCallOutcome, PostCallWorkflow
from postcall_models import (
    CREW_ACTIVITY,
    CREW_TASK_QUEUE,
    CREW_VERSION,
    WORKFLOW,
    CallEnded,
    CheckResult,
    CrewInput,
    CrewResult,
    workflow_id,
)
from postcall_models.codec import ENCODING, EncryptionCodec, data_converter
from voice_runtime.config import load_deployment
from voice_runtime.redaction import redactor_for

pytestmark = [pytest.mark.db, pytest.mark.asyncio(loop_scope="module")]

ROOT = Path(__file__).resolve().parents[3]
CLINIC = load_deployment(ROOT / "deployments/clinic-demo/deployment.yaml")
RAW_NAME = "Jordan Testwell"  # the rule pass misses a name without a cue; Presidio doesn't


def dsn() -> str:
    value = os.environ.get("DATABASE_URL")
    if not value:
        pytest.fail("DATABASE_URL not set; run via `make test` after `make up && make seed`")
    return value


GUARDED = {"kind": "reasoning_leak", "claims": [], "reason": "reasoning_stripped",
           "source": {"parts": ["note"], "sentences": 1, "words": 2, "after_spoken": True}}  # fmt: skip


# What the runtime records (D76); the second is from a newer runtime this worker can't read.
CALL_EVENTS = [
    {"kind": "transfer", "name": "warm", "outcome": "started", "at": "2026-12-09T22:04:05+00:00",
     "reason": "caller_requested"},
    {"kind": "hold_music", "name": "x", "outcome": "ok", "at": "2026-12-09T22:04:06+00:00"},
]  # fmt: skip


@pytest.fixture
def call_id() -> Iterator[str]:
    cid = str(uuid.uuid4())
    now = datetime.now(UTC)
    with psycopg.connect(dsn()) as conn:
        conn.execute(
            "insert into calls (id, customer_id, channel, started_at, ended_at, events)"
            " values (%s, 'clinic-demo', 'phone', %s, %s, %s)",
            (cid, now - timedelta(minutes=2), now, Jsonb(CALL_EVENTS)),
        )
        for seq, (role, text) in enumerate(
            [
                ("agent", "Thanks for calling Maple Grove Family Clinic, this is Ava."),
                ("caller", f"{RAW_NAME} here, I'd like to book a checkup."),
                ("agent", "Thanks. I have Tuesday at 2:30 PM. Shall I book it?"),
            ]
        ):
            # What the runtime notes on an agent turn the guardrail changed (categories, D70).
            noted = {"guardrail": [GUARDED]} if seq == 2 else {}
            conn.execute(
                "insert into transcript_turns"
                " (customer_id, call_id, seq, role, text, redacted, spoken_at, metadata)"
                " values ('clinic-demo', %s, %s, %s, %s, true, %s, %s)",
                (cid, seq, role, text, now, Jsonb(noted)),
            )
        for tool, outcome, status in (
            ("search_open_slots", "ok", 200),
            ("book_appointment", "slot_taken", 409),
        ):
            conn.execute(
                "insert into tool_audit_log (customer_id, call_id, tool, request, outcome,"
                " status_code, duration_ms) values ('clinic-demo', %s, %s, '{}', %s, %s, 12)",
                (cid, tool, outcome, status),
            )  # fmt: skip
    yield cid
    with psycopg.connect(dsn()) as conn, conn.transaction():
        conn.execute("delete from calls where id = %s", (cid,))  # cascades
        conn.execute("set local ringleader.audit_purge = 'on'")
        conn.execute("delete from tool_audit_log where call_id = %s", (cid,))


class Crew:
    """Stands in for the crew's worker: records what it was given."""

    def __init__(self, version: str = CREW_VERSION) -> None:
        self.inputs: list[CrewInput] = []
        self.version = version

    def activity(self) -> Any:
        @activity.defn(name=CREW_ACTIVITY)
        def run_crew(inp: CrewInput) -> CrewResult:
            self.inputs.append(inp)
            return CrewResult.model_validate(
                {
                    "call_id": inp.call_id, "customer_id": inp.customer_id,
                    "crew_version": self.version,
                    "summary": {"intent": "book a checkup", "outcome": "slot offered",
                                "resolved": False, "escalation_reason": None,
                                "sentiment": "neutral",
                                "summary": "Caller asked for a checkup; call me back on 202 555 0172."},
                    "qa": {"checks": [{"id": c.id, "result": "pass", "evidence": "[1]"}
                                      for c in inp.checklist]},
                    "followup": {"channel": inp.followup_channel, "subject": None,
                                 "body": "Hi [NAME], your checkup request is noted."},
                    "usage": {"model": inp.llm_model, "input_tokens": 3000,
                              "output_tokens": 400, "requests": 3, "usd": 0.0005,
                              "source": "provider"},
                }
            )  # fmt: skip

        return run_crew


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def env() -> AsyncIterator[WorkflowEnvironment]:
    e = await WorkflowEnvironment.start_time_skipping(data_converter=pydantic_data_converter)
    yield e
    await e.shutdown()


CODEC = EncryptionCodec(key_id="test", key=os.urandom(32))


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def encrypted_env() -> AsyncIterator[WorkflowEnvironment]:
    """Temporal's test server, with every client on it encrypting payloads (D49)."""
    e = await WorkflowEnvironment.start_time_skipping(data_converter=data_converter(CODEC))
    yield e
    await e.shutdown()


def activities(
    tmp_path: Path, crew_version: str = CREW_VERSION
) -> tuple[PostCallActivities, LocalWarehouse]:
    wh = LocalWarehouse(tmp_path / "w.duckdb")
    acts = PostCallActivities(dsn(), {}, sinks=lambda _d, _e: wh, crew_version=crew_version)
    return acts, wh


async def run_workflow(
    env: WorkflowEnvironment, acts: PostCallActivities, crew: Crew, ev: CallEnded, wid: str
) -> PostCallOutcome:
    queue = f"q-{uuid.uuid4()}"
    with ThreadPoolExecutor(4) as pool:
        async with (
            Worker(env.client, task_queue=queue, workflows=[PostCallWorkflow],
                   activities=acts.all(), activity_executor=pool, max_cached_workflows=0),
            Worker(env.client, task_queue=CREW_TASK_QUEUE, activities=[crew.activity()],
                   activity_executor=pool),
        ):  # fmt: skip
            out: PostCallOutcome = await env.client.execute_workflow(
                WORKFLOW, ev, id=wid, task_queue=queue, result_type=PostCallOutcome
            )
            return out


def table_counts(call: str) -> dict[str, int]:
    with psycopg.connect(dsn()) as conn:
        return {
            t: int(
                conn.execute(f"select count(*) from {t} where call_id = %s", (call,)).fetchone()[0]
            )  # type: ignore[index]
            for t in ("redacted_transcripts", "call_analyses")
        }


async def test_a_whole_call_runs_through_and_reruns_never_duplicate(
    env: WorkflowEnvironment, call_id: str, tmp_path: Path
) -> None:
    acts, wh = activities(tmp_path)
    crew = Crew()
    ev = CallEnded(call_id=call_id, customer_id="clinic-demo")
    out = await run_workflow(env, acts, crew, ev, workflow_id(call_id))
    assert out.qa_score == 1.0 and not out.crew_skipped

    # The crew saw only text after both passes: Presidio caught the name the rules missed.
    [inp] = crew.inputs
    text = " ".join(t.text for t in inp.turns)
    assert RAW_NAME not in text and "[NAME] here" in text
    search, book = inp.tool_events
    assert (search.tool, search.changes_records, search.backs_claims) == (
        "search_open_slots",
        False,
        [],
    )
    # The tool contract's facts travel with each event: the crew's env can't read it (D56).
    assert (book.tool, book.outcome) == ("book_appointment", "slot_taken")
    assert (
        book.changes_records and book.requires_verified_caller and book.backs_claims == ["booked"]
    )
    assert not search.requires_verified_caller
    assert [c.id for c in inp.checklist] == [c.id for c in CLINIC.post_call.qa_checklist]
    # The runtime's call events reach the crew; one it can't read is skipped (D76).
    [transfer] = inp.call_events
    assert (transfer.kind, transfer.name, transfer.outcome, transfer.reason) == (
        "transfer", "warm", "started", "caller_requested")  # fmt: skip

    first_db, first_wh = table_counts(call_id), {t: wh.count(t) for t in TABLES}
    assert first_db == {"redacted_transcripts": 3, "call_analyses": 1}
    assert first_wh["RAW.TRANSCRIPT_TURNS"] == 3 and first_wh["CURATED.QA_CHECKS"] == 5
    assert first_wh["RAW.GUARDRAIL_EVENTS"] == 1
    assert wh.guardrail_counts(call_id) == {"reasoning_leak": 1}

    # The whole workflow again (a backfill, say): nothing duplicates, the crew isn't paid twice.
    again = await run_workflow(env, acts, crew, ev, workflow_id(call_id) + "-rerun")
    assert again.crew_skipped and len(crew.inputs) == 1
    assert table_counts(call_id) == first_db
    assert {t: wh.count(t) for t in TABLES} == first_wh

    # And each step on its own, twice more.
    for _ in range(2):
        acts.redact(ev)
        acts.write_results(_stored(call_id))
        acts.load_warehouse(ev)
    assert table_counts(call_id) == first_db
    assert {t: wh.count(t) for t in TABLES} == first_wh


async def test_a_rerun_redoes_the_crew_only_when_its_version_changed(
    env: WorkflowEnvironment, call_id: str, tmp_path: Path
) -> None:
    ev = CallEnded(call_id=call_id, customer_id="clinic-demo")
    old_acts, wh = activities(tmp_path, crew_version="crew-old")
    old = Crew(version="crew-old")
    await run_workflow(env, old_acts, old, ev, workflow_id(call_id))
    assert _stored(call_id).crew_version == "crew-old"

    # The same version again: skipped.
    again = await run_workflow(env, old_acts, old, ev, workflow_id(call_id) + "-same")
    assert again.crew_skipped and len(old.inputs) == 1

    # A newer crew: the old result is not reused; the crew runs and its row replaces the old.
    new_acts, _ = activities(tmp_path, crew_version="crew-new")
    new = Crew(version="crew-new")
    out = await run_workflow(env, new_acts, new, ev, workflow_id(call_id) + "-new")
    assert not out.crew_skipped and len(new.inputs) == 1
    assert _stored(call_id).crew_version == "crew-new"
    assert table_counts(call_id)["call_analyses"] == 1
    assert wh.count("CURATED.CALL_SUMMARIES") == 1

    # And the newer version is now the one a re-run reuses.
    last = await run_workflow(env, new_acts, new, ev, workflow_id(call_id) + "-new-again")
    assert last.crew_skipped and len(new.inputs) == 1


async def test_the_crew_and_the_worker_share_one_version() -> None:
    assert PostCallActivities(dsn(), {}).crew_version == CREW_VERSION


def _stored(call_id: str) -> CrewResult:
    with psycopg.connect(dsn()) as conn:
        row = conn.execute(
            "select result from call_analyses where call_id = %s", (call_id,)
        ).fetchone()
    assert row
    return CrewResult.model_validate(row[0])


async def test_stored_results_are_scrubbed_once_more(
    env: WorkflowEnvironment, call_id: str, tmp_path: Path
) -> None:
    acts, wh = activities(tmp_path)
    await run_workflow(env, acts, Crew(), CallEnded(call_id=call_id, customer_id="clinic-demo"),
                       workflow_id(call_id))  # fmt: skip
    stored = _stored(call_id)
    assert "202 555 0172" not in stored.summary.summary  # the made-up number didn't survive
    assert stored.followup.body == "Hi [NAME], your checkup request is noted."
    a = wh.call_analysis(call_id)
    assert a is not None and "202 555 0172" not in a["summary"]["summary"]
    # The code's grounding check reaches the warehouse with the rest of the result (D64).
    assert a["summary"]["contradictions"] == stored.grounding.contradictions


async def test_a_warehouse_failure_midway_resumes_without_rerunning_the_crew(
    env: WorkflowEnvironment, call_id: str, tmp_path: Path
) -> None:
    acts, wh = activities(tmp_path)
    attempts: Counter[str] = Counter()

    class Flaky:
        def ensure_schema(self) -> None: ...

        def load(self, batch: Any) -> None:
            attempts["load"] += 1
            if attempts["load"] < 3:
                raise OSError("warehouse unreachable")
            wh.load(batch)

    acts.sinks = lambda _d, _e: Flaky()
    crew = Crew()
    out = await run_workflow(env, acts, crew, CallEnded(call_id=call_id, customer_id="clinic-demo"),
                             workflow_id(call_id))  # fmt: skip
    assert attempts["load"] == 3 and len(crew.inputs) == 1
    # The call, 3 turns, 2 tool events, 1 guardrail event, then the 3 curated rows + 5 checks.
    assert out.warehouse_rows == wh.count("RAW.CALLS") + 3 + 2 + 1 + 3 + 5


async def test_an_unknown_call_fails_without_retrying(
    env: WorkflowEnvironment, tmp_path: Path
) -> None:
    from temporalio.client import WorkflowFailureError

    acts, _ = activities(tmp_path)
    missing = str(uuid.uuid4())
    with pytest.raises(WorkflowFailureError):
        await run_workflow(env, acts, Crew(), CallEnded(call_id=missing, customer_id="clinic-demo"),
                           workflow_id(missing))  # fmt: skip


def test_scrub_runs_every_free_text_field_through_the_rule_redactor() -> None:
    result = CrewResult.model_validate(
        {
            "call_id": "c", "customer_id": "clinic-demo", "crew_version": "crew-1",
            "summary": {"intent": "x", "outcome": "y", "resolved": True,
                        "escalation_reason": "caller gave 202 555 0172", "sentiment": "neutral",
                        "summary": "Booked."},
            "qa": {"checks": [{"id": "a", "result": "pass", "evidence": "said 202 555 0172"}]},
            "followup": {"channel": "email", "subject": "Re 202 555 0172", "body": "Booked."},
            "usage": {"model": "m", "input_tokens": 1, "output_tokens": 1, "requests": 1,
                      "usd": 0.0, "source": "estimate"},
        }
    )  # fmt: skip
    clean = scrub(result, redactor_for(CLINIC))
    dumped = clean.model_dump_json()
    assert "202 555 0172" not in dumped and dumped.count("[PHONE]") == 3
    assert clean.qa.checks == [CheckResult(id="a", result="pass", evidence="said [PHONE]")]


# -- payload encryption (D49) ----------------------------------------------------------------


def _payloads(message: Any) -> Iterator[Payload]:
    """Every Payload anywhere in a protobuf message (a workflow's history events)."""
    if isinstance(message, Payload):
        yield message
        return
    for field, value in message.ListFields():
        if field.message_type is None:
            continue
        if field.label == field.LABEL_REPEATED:
            items = value.values() if hasattr(value, "values") else value
            for item in items:
                if hasattr(item, "ListFields"):
                    yield from _payloads(item)
        else:
            yield from _payloads(value)


async def test_an_encrypted_workflow_runs_end_to_end_and_its_history_is_unreadable(
    encrypted_env: WorkflowEnvironment, call_id: str, tmp_path: Path
) -> None:
    acts, wh = activities(tmp_path)
    crew = Crew()
    ev = CallEnded(call_id=call_id, customer_id="clinic-demo")
    out = await run_workflow(encrypted_env, acts, crew, ev, workflow_id(call_id))

    # The workflow did everything it does unencrypted.
    assert out.qa_score == 1.0 and not out.crew_skipped
    assert "[NAME] here" in " ".join(t.text for t in crew.inputs[0].turns)
    assert table_counts(call_id) == {"redacted_transcripts": 3, "call_analyses": 1}
    assert wh.count("RAW.TRANSCRIPT_TURNS") == 3

    # What Temporal stored: every payload encrypted, none of the call readable in it.
    history = await encrypted_env.client.get_workflow_handle(workflow_id(call_id)).fetch_history()
    stored = [p for e in history.events for p in _payloads(e)]
    assert len(stored) >= 10  # the event, each step's input and result, the outcome
    assert all(p.metadata["encoding"] == ENCODING for p in stored)
    raw = b"".join(e.SerializeToString() for e in history.events)
    for plaintext in ("[NAME] here", "book a checkup", "Maple Grove", "Tuesday at 2:30",
                      "your checkup request", "clinic-demo", "slot offered"):  # fmt: skip
        assert plaintext.encode() not in raw, plaintext


async def test_failure_messages_are_encrypted_too(
    encrypted_env: WorkflowEnvironment, tmp_path: Path
) -> None:
    acts, _ = activities(tmp_path)
    missing = str(uuid.uuid4())
    ev = CallEnded(call_id=missing, customer_id="clinic-demo")
    with pytest.raises(WorkflowFailureError):
        await run_workflow(encrypted_env, acts, Crew(), ev, workflow_id(missing))
    history = await encrypted_env.client.get_workflow_handle(workflow_id(missing)).fetch_history()
    # The activity's message ("no call <id>") is in the history only as an encrypted payload.
    raw = b"".join(e.SerializeToString() for e in history.events)
    assert f"no call {missing}".encode() not in raw


async def test_a_worker_without_the_key_cannot_read_the_workflow(
    encrypted_env: WorkflowEnvironment, call_id: str, tmp_path: Path
) -> None:
    acts, _ = activities(tmp_path)
    ev = CallEnded(call_id=call_id, customer_id="clinic-demo")
    await run_workflow(encrypted_env, acts, Crew(), ev, workflow_id(call_id))
    history = await encrypted_env.client.get_workflow_handle(workflow_id(call_id)).fetch_history()
    first = next(p for e in history.events for p in _payloads(e))
    other = EncryptionCodec(key_id="test", key=os.urandom(32))
    with pytest.raises(InvalidTag):
        other.decrypt(first)
    assert CODEC.decrypt(first).metadata["encoding"] == b"json/plain"
