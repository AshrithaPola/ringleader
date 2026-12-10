"""Compliance lines at the start of every call (D45): AI disclosure and recording consent.

Each deployment sets both lines (`compliance:` in deployment.yaml; the schema requires them).
They are spoken as part of the opening, after the greeting's statements and before its closing
question, so the opening still ends on the question. With `uninterruptible_opening` (the
default) the caller is muted until the opening has been spoken once, so it can't be talked
over. The call record keeps the exact text and whether the opening was delivered: started and
finished playing before the call ended.
"""

import asyncio
import re
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    InterruptionFrame,
    TranscriptionFrame,
)
from pipecat.observers.base_observer import BaseObserver, FramePushed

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
