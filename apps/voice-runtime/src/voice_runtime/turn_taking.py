"""Barge-in rule: while Ava speaks, 2+ words interrupt, and so does any configured interrupt word."""

import re

from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    Frame,
    InterimTranscriptionFrame,
    TranscriptionFrame,
)
from pipecat.turns.user_start import MinWordsUserTurnStartStrategy

_WORD = re.compile(r"[a-z']+")


class InterruptWordsUserTurnStartStrategy(MinWordsUserTurnStartStrategy):  # type: ignore[no-untyped-call]
    def __init__(self, *, min_words: int, interrupt_words: list[str]) -> None:
        super().__init__(min_words=min_words)
        self._interrupt_words = frozenset(w.lower() for w in interrupt_words)
        self._ava_speaking = False

    async def process_frame(self, frame: Frame) -> None:
        if isinstance(frame, BotStartedSpeakingFrame):
            self._ava_speaking = True
        elif isinstance(frame, BotStoppedSpeakingFrame):
            self._ava_speaking = False
        elif (
            isinstance(frame, TranscriptionFrame | InterimTranscriptionFrame)
            and self._ava_speaking
            and self._interrupt_words.intersection(_WORD.findall(frame.text.lower()))
        ):
            await self.report_user_turn_started()
            return
        await super().process_frame(frame)
