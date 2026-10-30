import asyncio

import pytest
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    Frame,
    InterimTranscriptionFrame,
    InterruptionFrame,
    UserStartedSpeakingFrame,
)
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import LLMContextAggregatorPair
from pipecat.tests.utils import run_test

from voice_runtime.pipeline import user_turn_params


def _downstream(frames: list[Frame]) -> list[type[Frame]]:
    user = LLMContextAggregatorPair(LLMContext(), user_params=user_turn_params()).user()
    down, _ = asyncio.run(run_test(user, frames_to_send=frames))
    return [type(f) for f in down]


def _heard(text: str) -> InterimTranscriptionFrame:
    return InterimTranscriptionFrame(text, "caller", "2026-10-30T19:45:00Z")


@pytest.mark.parametrize("backchannel", ["mm-hmm", "okay", "yeah"])
def test_backchannel_does_not_interrupt_ava(backchannel: str) -> None:
    down = _downstream([BotStartedSpeakingFrame(), _heard(backchannel)])
    assert InterruptionFrame not in down
    assert UserStartedSpeakingFrame not in down


def test_two_words_interrupt_ava() -> None:
    down = _downstream([BotStartedSpeakingFrame(), _heard("wait, that's wrong")])
    assert UserStartedSpeakingFrame in down
    assert InterruptionFrame in down


def test_one_word_starts_a_turn_when_ava_is_silent() -> None:
    assert UserStartedSpeakingFrame in _downstream([_heard("yes")])
