"""Compliance lines (D45): every deployment discloses AI and recording in its opening, the caller
can't talk over it, and the call record keeps what was said and whether it was delivered."""

import asyncio
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest
import yaml
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    InterruptionFrame,
    TranscriptionFrame,
)
from pipecat.processors.frame_processor import FrameDirection
from pipecat.turns.user_mute import MuteUntilFirstBotCompleteUserMuteStrategy
from pydantic import ValidationError
from test_flows import CLINIC, HAPPY_BOOKING, Call

from voice_runtime.compliance import ComplianceRecord, OpeningHold, OpeningObserver, opening
from voice_runtime.config import load_deployment
from voice_runtime.config.models import Deployment
from voice_runtime.guardrail import Evidence, check
from voice_runtime.pipeline import user_turn_params
from voice_runtime.redaction import redactor_for
from voice_runtime.transcripts import Transcript, Turn, save_transcript

ROOT = Path(__file__).parents[3]
DEPLOYMENTS = sorted(ROOT.glob("deployments/*/deployment.yaml"))


# -- every deployment, enforced ---------------------------------------------------------------


@pytest.mark.parametrize("path", DEPLOYMENTS, ids=lambda p: p.parent.name)
def test_every_deployment_discloses_ai_and_recording_in_its_opening(path: Path) -> None:
    d = load_deployment(path)
    c = d.compliance
    said = opening(d)
    assert c.ai_disclosure.strip() in said and c.recording_consent.strip() in said
    assert said.index(c.ai_disclosure.strip()) < said.index(c.recording_consent.strip())
    if d.agent.greeting.strip().endswith("?"):  # the opening still ends on the question
        assert said.endswith(d.agent.greeting.strip().rsplit(". ", 1)[-1])
    assert c.uninterruptible_opening is not False, "a deployment turned the safeguard off"
    # The output guardrail lets the opening through (it is approved text).
    assert check(said, Evidence(d, datetime.now(UTC))).ok


def test_a_deployment_without_the_lines_does_not_load() -> None:
    raw = yaml.safe_load(DEPLOYMENTS[0].read_text())
    del raw["compliance"]
    with pytest.raises(ValidationError, match="compliance"):
        Deployment.model_validate(raw)
    raw = yaml.safe_load(DEPLOYMENTS[0].read_text())
    raw["compliance"]["ai_disclosure"] = "Hi."  # too short to disclose anything
    with pytest.raises(ValidationError):
        Deployment.model_validate(raw)


def test_lines_go_before_the_closing_question_or_after_a_plain_greeting() -> None:
    def with_greeting(text: str) -> Deployment:
        return CLINIC.model_copy(
            update={"agent": CLINIC.agent.model_copy(update={"greeting": text})}
        )

    c = CLINIC.compliance
    lines = f"{c.ai_disclosure.strip()} {c.recording_consent.strip()}"
    assert opening(with_greeting("Hello, this is Ava. How can I help?")) == (
        f"Hello, this is Ava. {lines} How can I help?"
    )
    assert opening(with_greeting("Hello, this is Ava.")) == f"Hello, this is Ava. {lines}"


# -- the caller can't talk over it -------------------------------------------------------------


def test_the_caller_is_muted_until_the_opening_has_played() -> None:
    mutes = user_turn_params(CLINIC).user_mute_strategies or []
    assert any(isinstance(m, MuteUntilFirstBotCompleteUserMuteStrategy) for m in mutes)
    off = CLINIC.model_copy(update={"compliance": CLINIC.compliance.model_copy(
        update={"uninterruptible_opening": False})})  # fmt: skip
    mutes = user_turn_params(off).user_mute_strategies or []
    assert not any(isinstance(m, MuteUntilFirstBotCompleteUserMuteStrategy) for m in mutes)


def test_the_opening_is_the_first_thing_said_in_a_call() -> None:
    call = Call(HAPPY_BOOKING).run("I'd like to book.")
    assert call.tts.said[0] == opening(CLINIC)


# -- the record ------------------------------------------------------------------------------


def _push(observer: OpeningObserver, frame: object, first: bool = True) -> None:
    asyncio.run(observer.on_push_frame(SimpleNamespace(frame=frame, first_push=first)))  # type: ignore[arg-type]


def test_the_opening_counts_as_delivered_once_it_has_played_through() -> None:
    record = ComplianceRecord.for_deployment(CLINIC)
    observer = OpeningObserver(record)
    assert not record.delivered
    _push(observer, BotStartedSpeakingFrame())
    _push(observer, BotStoppedSpeakingFrame(), first=False)  # a re-broadcast: ignored
    assert not record.delivered
    _push(observer, BotStoppedSpeakingFrame())
    assert record.delivered
    _push(observer, BotStartedSpeakingFrame())  # later replies change nothing
    _push(observer, InterruptionFrame())
    j = record.as_json()
    assert j["delivered"] is True and j["interrupted"] is False
    assert j["ai_disclosure"] == CLINIC.compliance.ai_disclosure.strip()


def test_an_interrupted_or_unplayed_opening_is_not_delivered() -> None:
    cut = ComplianceRecord.for_deployment(CLINIC)
    observer = OpeningObserver(cut)
    for frame in (BotStartedSpeakingFrame(), InterruptionFrame(), BotStoppedSpeakingFrame()):
        _push(observer, frame)
    assert not cut.delivered and cut.as_json()["interrupted"] is True
    hung_up = ComplianceRecord.for_deployment(CLINIC)
    _push(OpeningObserver(hung_up), BotStartedSpeakingFrame())  # the caller left mid-opening
    assert not hung_up.delivered and hung_up.as_json()["opening_finished_at"] is None


@pytest.mark.db
def test_the_call_record_keeps_the_lines_and_delivery() -> None:
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        pytest.fail("DATABASE_URL not set; run via `make test` after `make up && make seed`")
    call_id = str(uuid.uuid4())
    t = Transcript(call_id, "clinic-demo", "phone")
    t.turns = [Turn("agent", opening(CLINIC), datetime.now(UTC))]
    t.compliance = ComplianceRecord.for_deployment(CLINIC)
    t.compliance.opening_started_at = t.compliance.opening_finished_at = datetime.now(UTC)
    save_transcript(dsn, t, redactor_for(CLINIC))
    with psycopg.connect(dsn) as conn:
        try:
            (saved,) = conn.execute("select compliance from calls where id = %s",
                                    (call_id,)).fetchone()  # type: ignore[misc]  # fmt: skip
            assert saved["delivered"] is True
            assert saved["recording_consent"] == CLINIC.compliance.recording_consent.strip()
        finally:
            conn.execute("delete from calls where id = %s", (call_id,))
            conn.commit()


# -- what the caller says over the opening (D78) ---------------------------------------------


def _hold_run(
    frames: list[tuple[object, FrameDirection]], record: ComplianceRecord
) -> list[object]:
    """Frames through an OpeningHold; what it sends downstream, in order."""
    hold = OpeningHold(record)
    sent: list[object] = []

    async def push(frame: object, direction: FrameDirection = FrameDirection.DOWNSTREAM) -> None:
        if direction is FrameDirection.DOWNSTREAM:
            sent.append(frame)

    async def cancel(task: asyncio.Task[None], *_: object) -> None:
        task.cancel()

    async def run() -> None:
        hold.push_frame = push  # type: ignore[method-assign]
        hold.create_task = lambda coro, *_: asyncio.create_task(coro)  # type: ignore[method-assign,assignment]
        hold.cancel_task = cancel  # type: ignore[method-assign,assignment]
        for frame, direction in frames:
            if isinstance(frame, float):  # a pause
                await asyncio.sleep(frame)
                continue
            await OpeningHold.process_frame(hold, frame, direction)  # type: ignore[arg-type]
        await asyncio.sleep(0)

    asyncio.run(run())
    return sent


UP, DOWN = FrameDirection.UPSTREAM, FrameDirection.DOWNSTREAM


def _said(text: str) -> TranscriptionFrame:
    return TranscriptionFrame(text, "caller", "2026-12-09T22:45:52Z", finalized=True)


def test_words_said_over_the_opening_are_the_first_turn_once_it_ends() -> None:
    sent = _hold_run([(BotStartedSpeakingFrame(), UP), (_said("Hi,"), DOWN),
                      (_said("I need an appointment."), DOWN), (BotStoppedSpeakingFrame(), UP),
                      (InterruptionFrame(), UP)],  # the turn's start, back from the aggregator
                     ComplianceRecord.for_deployment(CLINIC))  # fmt: skip
    kinds = [type(f).__name__ for f in sent]
    assert kinds == ["ProposedUserStartedSpeakingFrame", "TranscriptionFrame",
                     "ProposedUserStoppedSpeakingFrame"]  # fmt: skip
    assert sent[1].text == "Hi, I need an appointment."  # type: ignore[attr-defined]


def test_the_held_turn_ends_after_the_interruption_its_start_broadcasts() -> None:
    """The aggregator resets its queue when it interrupts: a stop sent before the interruption
    was lost, and the held words came back in the next turn (20b retest, 2026-12-10)."""
    record = ComplianceRecord.for_deployment(CLINIC)
    before = _hold_run([(BotStartedSpeakingFrame(), UP), (_said("Hi."), DOWN),
                        (BotStoppedSpeakingFrame(), UP)], record)  # fmt: skip
    assert [type(f).__name__ for f in before] == ["ProposedUserStartedSpeakingFrame",
                                                  "TranscriptionFrame"]  # fmt: skip
    # No interruption at all: the stop still comes, after STOP_FALLBACK_S, and only once.
    late = _hold_run([(BotStartedSpeakingFrame(), UP), (_said("Hi."), DOWN),
                      (BotStoppedSpeakingFrame(), UP), (OpeningHold.STOP_FALLBACK_S + 0.2, UP),
                      (InterruptionFrame(), UP)], record)  # fmt: skip
    assert [type(f).__name__ for f in late].count("ProposedUserStoppedSpeakingFrame") == 1


def test_after_the_opening_everything_passes_through() -> None:
    later = _said("And one more thing.")
    sent = _hold_run([(BotStartedSpeakingFrame(), UP), (BotStoppedSpeakingFrame(), UP),
                      (later, DOWN)], ComplianceRecord.for_deployment(CLINIC))  # fmt: skip
    assert sent == [later]


def test_nothing_is_handed_on_when_the_opening_was_cut_short_or_nothing_was_said() -> None:
    cut = ComplianceRecord.for_deployment(CLINIC)
    cut.interrupted = True  # an emergency heard during it (D50): that path has the words
    assert _hold_run([(BotStartedSpeakingFrame(), UP), (_said("chest pain"), DOWN),
                      (BotStoppedSpeakingFrame(), UP)], cut) == []  # fmt: skip
    quiet = _hold_run([(BotStartedSpeakingFrame(), UP), (_said("  "), DOWN),
                       (BotStoppedSpeakingFrame(), UP)], ComplianceRecord.for_deployment(CLINIC))  # fmt: skip
    assert quiet == []
