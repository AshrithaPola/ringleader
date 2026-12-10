"""Compliance lines at the start of every call (D45): AI disclosure and recording consent.

Each deployment sets both lines (`compliance:` in deployment.yaml; the schema requires them).
They are spoken as part of the opening, after the greeting's statements and before its closing
question, so the opening still ends on the question. With `uninterruptible_opening` (the
default) the caller is muted until the opening has been spoken once, so it can't be talked
over. The call record keeps the exact text and whether the opening was delivered: started and
finished playing before the call ended. What the caller says over it isn't lost: OpeningHold
keeps it and hands it on as their first turn once the opening has been spoken (D78).
"""

import asyncio
import re
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from loguru import logger
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    ErrorFrame,
    Frame,
    InterimTranscriptionFrame,
    InterruptionFrame,
    ProposedUserStartedSpeakingFrame,
    ProposedUserStoppedSpeakingFrame,
    TranscriptionFrame,
)
from pipecat.observers.base_observer import BaseObserver, FramePushed
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.utils.time import time_now_iso8601

from voice_runtime.config import Deployment

SENTENCE = re.compile(r"(?<=[.!?])\s+")


def opening(d: Deployment) -> str:
    """The greeting with both compliance lines in it, before its closing question if any."""
    c = d.compliance
    lines = [c.ai_disclosure.strip(), c.recording_consent.strip()]
    parts = SENTENCE.split(d.agent.greeting.strip())
    if len(parts) > 1 and parts[-1].endswith("?"):
        return " ".join([*parts[:-1], *lines, parts[-1]])
    return " ".join([d.agent.greeting.strip(), *lines])


@dataclass
class ComplianceRecord:
    """What the caller was told and whether they heard it; saved on the call (calls.compliance)."""

    ai_disclosure: str
    recording_consent: str
    uninterruptible: bool
    opening_started_at: datetime | None = None
    opening_finished_at: datetime | None = None
    interrupted: bool = False  # cut off before it finished (only possible if interruptible)

    @classmethod
    def for_deployment(cls, d: Deployment) -> "ComplianceRecord":
        c = d.compliance
        return cls(c.ai_disclosure.strip(), c.recording_consent.strip(),
                   c.uninterruptible_opening is not False)  # fmt: skip

    @property
    def delivered(self) -> bool:
        return self.opening_finished_at is not None and not self.interrupted

    def as_json(self) -> dict[str, Any]:
        def iso(t: datetime | None) -> str | None:
            return t.isoformat() if t else None

        return {
            "ai_disclosure": self.ai_disclosure,
            "recording_consent": self.recording_consent,
            "uninterruptible": self.uninterruptible,
            "delivered": self.delivered,
            "interrupted": self.interrupted,
            "opening_started_at": iso(self.opening_started_at),
            "opening_finished_at": iso(self.opening_finished_at),
        }


class OpeningObserver(BaseObserver):
    """Marks the opening delivered when the agent's first utterance finishes playing."""

    def __init__(
        self,
        record: ComplianceRecord,
        on_started: Callable[[], None] | None = None,
        on_interrupted: Callable[[], None] | None = None,
    ) -> None:
        """on_started / on_interrupted: e.g. put the opening in the transcript and mark it."""
        super().__init__()
        self.record = record
        self._on_started, self._on_interrupted = on_started, on_interrupted

    async def on_push_frame(self, data: FramePushed) -> None:
        r, frame = self.record, data.frame
        if r.opening_finished_at is not None or not data.first_push:
            return
        if isinstance(frame, BotStartedSpeakingFrame) and not r.opening_started_at:
            r.opening_started_at = datetime.now(UTC)
            if self._on_started:
                self._on_started()
        elif isinstance(frame, InterruptionFrame) and r.opening_started_at:
            r.interrupted = True
            if self._on_interrupted:
                self._on_interrupted()
        elif isinstance(frame, BotStoppedSpeakingFrame) and r.opening_started_at:
            r.opening_finished_at = datetime.now(UTC)


class OpeningEmergencyWatch(BaseObserver):
    """While the caller is muted for the opening (D45), their words are still transcribed but
    dropped. This watches those transcriptions for the deployment's escalation keywords: on a
    match the opening is cut short and the call escalates at once (D50), instead of the caller
    having to say it again after ~20 s of disclosures. Fires once per call."""

    def __init__(
        self,
        record: ComplianceRecord,
        keywords: list[str],
        on_heard: Callable[[str], Coroutine[Any, Any, None]],
    ) -> None:
        super().__init__()
        self.record = record
        self.keywords = [k.lower() for k in keywords if k.strip()]
        self._on_heard = on_heard
        self._fired = False
        self._tasks: set[asyncio.Task[None]] = set()

    async def on_push_frame(self, data: FramePushed) -> None:
        frame = data.frame
        if self._fired or not self.keywords or self.record.opening_finished_at is not None:
            return
        if not isinstance(frame, TranscriptionFrame) or not data.first_push:
            return
        if not any(k in frame.text.lower().replace("\u2019", "'") for k in self.keywords):
            return
        self._fired = True
        task = asyncio.create_task(self._on_heard(frame.text))  # never block the pipeline
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)


class OpeningHold(FrameProcessor):
    """Between STT and the user aggregator, while the caller is muted for the opening (D45):
    what they say is kept here instead of being dropped, and once the opening has been spoken
    it goes on as their first turn, through the aggregator like any turn (D78). Live, "Hi, I
    need an appointment" said over the disclosures was lost, and Ava asked "How can I help
    today?" as if nothing had been said.

    Not handed on if the opening was cut short (an emergency heard during it, D50: that path
    has the words already). Words only: a turn of noise with no transcript stays dropped.

    The turn's proposed stop goes on only after the interruption its start broadcasts has
    passed back up through here (or after STOP_FALLBACK_S). The aggregator resets its queue when
    it interrupts, and a stop queued behind the transcript was lost with it: the turn never
    ended, and its words came back in the caller's next turn (the 20b retest, 2026-12-10)."""

    STOP_FALLBACK_S = 0.5

    def __init__(self, record: ComplianceRecord) -> None:
        super().__init__()
        self.record = record
        self._held: list[str] = []
        self._started = False
        self._done = False
        self._stop_owed = False
        self._stop_task: asyncio.Task[None] | None = None

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if self._done:
            await self.push_frame(frame, direction)
            if direction is FrameDirection.UPSTREAM and isinstance(frame, InterruptionFrame):
                await self._end_turn()
            return
        if direction is FrameDirection.DOWNSTREAM and isinstance(frame, TranscriptionFrame):
            if frame.text.strip():
                self._held.append(frame.text.strip())
                logger.info("opening: caller words held", turns=len(self._held),
                            words=sum(len(t.split()) for t in self._held))  # fmt: skip
            return  # muted downstream anyway; kept here instead
        if direction is FrameDirection.DOWNSTREAM and isinstance(frame, InterimTranscriptionFrame):
            return
        await self.push_frame(frame, direction)
        if direction is not FrameDirection.UPSTREAM:
            return
        if isinstance(frame, BotStartedSpeakingFrame):
            self._started = True
        elif (isinstance(frame, BotStoppedSpeakingFrame) and self._started) or (
            isinstance(frame, ErrorFrame) and not self._started
        ):
            # The aggregator, upstream of here, has seen this frame and unmuted the caller.
            self._done = True
            await self._hand_on()

    async def _hand_on(self) -> None:
        held, self._held = " ".join(self._held), []
        if not held:
            return
        if self.record.interrupted:
            logger.info("opening: held words dropped (the opening was cut short)")
            return
        logger.info("opening: held words handed on as the caller's first turn",
                    words=len(held.split()))  # fmt: skip
        # As Flux reports a turn: a proposed start, the final transcript, a proposed stop.
        await self.push_frame(ProposedUserStartedSpeakingFrame())
        await self.push_frame(TranscriptionFrame(held, "", time_now_iso8601(), finalized=True))
        self._stop_owed = True
        self._stop_task = self.create_task(self._stop_fallback(), f"{self}::stop_fallback")

    async def _stop_fallback(self) -> None:
        await asyncio.sleep(self.STOP_FALLBACK_S)
        self._stop_task = None
        await self._end_turn()

    async def _end_turn(self) -> None:
        """The held turn's proposed stop, once (see the class docstring)."""
        if not self._stop_owed:
            return
        self._stop_owed = False
        if self._stop_task:
            task, self._stop_task = self._stop_task, None
            await self.cancel_task(task)
        await self.push_frame(ProposedUserStoppedSpeakingFrame())

    async def cleanup(self) -> None:
        await super().cleanup()  # type: ignore[no-untyped-call]
        if self._stop_task:
            await self.cancel_task(self._stop_task)
