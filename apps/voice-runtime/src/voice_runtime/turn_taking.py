"""Barge-in rule: while Ava speaks, 2+ words interrupt, and so does any configured interrupt word.

Fillers ("mm-hmm", "uh-huh", "yeah", "okay") count as no words, so a listener's backchannel
never cuts her off, even two of them in a row (D78). Each decision taken while she speaks is
logged at INFO: counts and the matched interrupt word (a word from the deployment's own list),
never what the caller said.
"""

import re

from loguru import logger
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    Frame,
    InterimTranscriptionFrame,
    InterruptionFrame,
    TranscriptionFrame,
)
from pipecat.observers.base_observer import BaseObserver, FramePushed
from pipecat.processors.frame_processor import FrameDirection
from pipecat.turns.user_start import MinWordsUserTurnStartStrategy

_WORD = re.compile(r"[a-z']+")

# Filler spellings vary with the transcriber: Flux wrote "mm-hmm" as "Mhmm" in the 20b retest
# (2026-12-10), which wasn't listed, so it counted as a word. Each family is rewritten to one
# spelling before words are counted. "uh-uh" (no) is not "uh-huh" and is left alone.
_FILLER_SPELLINGS = [
    (re.compile(r"\bm+(?:[\s-]*h+m+)+\b"), "mhm"),  # mhm, mhmm, mmhmm, mm-hmm, mm hmm
    (re.compile(r"\bu+h*[\s-]*h+u+h+\b"), "uhhuh"),  # uh huh, uh-huh, uhhuh
    (re.compile(r"\bh+m+\b"), "hmm"),
    (re.compile(r"\bu+m+\b"), "um"),
    (re.compile(r"\bu+h+\b"), "uh"),
    (re.compile(r"\bm{2,}\b"), "mm"),
    (re.compile(r"\ba+h+\b"), "ah"),
    (re.compile(r"\bo+h+\b"), "oh"),
    (re.compile(r"\by+e+a+h*\b"), "yeah"),  # yea, yeahh
    (re.compile(r"\by+u+p+\b"), "yep"),
    (re.compile(r"\b(?:o+k+a+y+|okey|m'?kay|kay)\b"), "okay"),
]

# Said by someone listening, not someone taking the turn (after _FILLER_SPELLINGS).
FILLERS = frozenset({
    "mhm", "uhhuh", "mm", "hmm", "uh", "huh", "um", "ah", "oh", "aha",
    "yeah", "yep", "yes", "ok", "okay", "right", "sure", "alright",
})  # fmt: skip

# A turn made only of these asks Ava to stop and listen ("Stop. Wait.", "Hold on, sorry"); it
# needs one of YIELD_CORE, so "Sorry?" (say that again) and "No." (an answer) are not it.
YIELD_CORE = frozenset({"stop", "wait", "hold", "hang", "pause", "sec", "second", "moment"})
YIELD_WORDS = YIELD_CORE | FILLERS | frozenset({
    "on", "a", "one", "just", "sorry", "please", "excuse", "me", "minute", "actually",
})  # fmt: skip
YIELD_LINE = "Sure, go ahead."

# How the transcriber mishears yield words at the end of a turn ("Stop. Wait." came back as
# "Stop. We" in the 20b retest, 2026-12-10). Only in a turn that already has a YIELD_CORE word:
# "We." alone is not a request to wait.
YIELD_SOUNDALIKES = frozenset({
    "we", "way", "weight", "weigh", "wade", "wake",  # wait ("Wait, what?" is a question)
    "old", "hole", "holed", "hold's",  # hold
    "stopped", "stops", "top", "stuff",  # stop
    "hand", "hung",  # hang
    "paws", "pose",  # pause
})  # fmt: skip


def words(text: str) -> list[str]:
    lowered = text.lower().replace("\u2019", "'")
    for spelling, filler in _FILLER_SPELLINGS:
        lowered = spelling.sub(filler, lowered)
    return _WORD.findall(lowered)


def counted_words(text: str) -> int:
    """Words that can take the turn from Ava: fillers don't count."""
    return sum(1 for w in words(text) if w not in FILLERS)


def only_yield(text: str) -> bool:
    """The turn only asks Ava to stop and listen: never a reason to end the call (D78). With a
    YIELD_CORE word heard, a sound-alike of one counts too ("Stop. We")."""
    said = set(words(text))
    if not said or not YIELD_CORE & said:
        return False
    return said <= YIELD_WORDS | YIELD_SOUNDALIKES


ASK_TO_WAIT = re.compile(r"\b(?:stop|wait|pause|hold on|hang on)\b")
ENDING = re.compile(
    r"\b(?:bye|goodbye|that's (?:all|it)|nothing else|no thanks|hang up|end the call)\b"
)


def asks_to_wait(text: str) -> bool:
    """The caller asks Ava to stop or wait, and doesn't say goodbye: "Actually, stop, I need to
    think" must not end the call either (D78). "Wait, that's all, bye" may."""
    lowered = " ".join(words(text))
    return bool(ASK_TO_WAIT.search(lowered)) and not ENDING.search(lowered)


class InterruptWordsUserTurnStartStrategy(MinWordsUserTurnStartStrategy):  # type: ignore[no-untyped-call]
    def __init__(self, *, min_words: int, interrupt_words: list[str]) -> None:
        super().__init__(min_words=min_words)
        self._interrupt_words = frozenset(w.lower() for w in interrupt_words)
        self._ava_speaking = False
        self._refused_logged = False  # one "kept talking" line per caller turn, not per update

    async def process_frame(self, frame: Frame) -> None:
        if isinstance(frame, BotStartedSpeakingFrame):
            self._ava_speaking = True
            self._refused_logged = False
        elif isinstance(frame, BotStoppedSpeakingFrame):
            self._ava_speaking = False
        elif isinstance(frame, TranscriptionFrame | InterimTranscriptionFrame):
            await self._transcribed(frame)
            return
        await super().process_frame(frame)

    async def _transcribed(self, frame: TranscriptionFrame | InterimTranscriptionFrame) -> None:
        said = words(frame.text)
        if not self._ava_speaking:
            # Ava is listening: one word of any kind is a turn ("Yeah." answers her question).
            if said:
                await self.report_user_turn_started()
            else:
                await self.trigger_reset_aggregation()  # type: ignore[no-untyped-call]
            return
        interim = isinstance(frame, InterimTranscriptionFrame)
        matched = sorted(self._interrupt_words.intersection(said))
        counted = sum(1 for w in said if w not in FILLERS)
        if matched or counted >= self._min_words:
            logger.info(
                "barge-in: Ava interrupted",
                why="interrupt_word" if matched else "words",
                interrupt_word=matched[0] if matched else None,
                words=len(said), counted=counted, interim=interim,
            )  # fmt: skip
            await self.report_user_turn_started()
            return
        if said and not self._refused_logged and not interim:
            self._refused_logged = True
            logger.info(
                "barge-in: Ava kept talking",
                why="fillers" if not counted else "too_few_words",
                words=len(said), counted=counted, min_words=self._min_words,
            )  # fmt: skip
        await self.trigger_reset_aggregation()  # type: ignore[no-untyped-call]

    async def handle_user_turn_started(self) -> None:
        await super().handle_user_turn_started()  # type: ignore[no-untyped-call]
        self._refused_logged = False


class SpeechLog(BaseObserver):
    """When Ava starts and stops speaking, and each interruption, at INFO (D78): with the
    barge-in decisions and the caller-turn lines, a call's turn-taking can be read from its
    log alone. Live, a failed barge-in test couldn't be explained from it."""

    async def on_push_frame(self, data: FramePushed) -> None:
        # Broadcast frames go both ways; the downstream copy is enough.
        if not data.first_push or data.direction is not FrameDirection.DOWNSTREAM:
            return
        if isinstance(data.frame, BotStartedSpeakingFrame):
            logger.info("Ava started speaking")
        elif isinstance(data.frame, BotStoppedSpeakingFrame):
            logger.info("Ava stopped speaking")
        elif isinstance(data.frame, InterruptionFrame):
            logger.info("interruption", by=type(data.source).__name__)
