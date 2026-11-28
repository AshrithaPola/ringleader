import asyncio
from pathlib import Path

import pytest
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    Frame,
    InterimTranscriptionFrame,
    InterruptionFrame,
    UserStartedSpeakingFrame,
)
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import LLMContextAggregatorPair
from pipecat.tests.utils import run_test

from voice_runtime.config import load_deployment
from voice_runtime.pipeline import user_turn_params

CLINIC = load_deployment(Path(__file__).parents[3] / "deployments/clinic-demo/deployment.yaml")


# The opening has played: until then the caller is muted (D45, tested below).
OPENING_PLAYED: list[Frame] = [BotStartedSpeakingFrame(), BotStoppedSpeakingFrame()]


def _downstream(frames: list[Frame], *, after_opening: bool = True) -> list[type[Frame]]:
    user = LLMContextAggregatorPair(LLMContext(), user_params=user_turn_params(CLINIC)).user()
    sent = [*(OPENING_PLAYED if after_opening else []), *frames]
    down, _ = asyncio.run(run_test(user, frames_to_send=sent))
    return [type(f) for f in down]


def test_nothing_interrupts_the_opening() -> None:
    for words in ("wait, that's wrong", "Stop.", "I need a person now"):
        down = _downstream([BotStartedSpeakingFrame(), _heard(words)], after_opening=False)
        assert InterruptionFrame not in down and UserStartedSpeakingFrame not in down, words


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


@pytest.mark.parametrize("word", ["Stop.", "Wait", "No.", "goodbye", "No, it's March"])
def test_interrupt_words_cut_ava_off(word: str) -> None:
    down = _downstream([BotStartedSpeakingFrame(), _heard(word)])
    assert InterruptionFrame in down


@pytest.mark.parametrize("not_a_command", ["know", "nope", "okay", "noted"])
def test_lookalike_single_words_do_not(not_a_command: str) -> None:
    down = _downstream([BotStartedSpeakingFrame(), _heard(not_a_command)])
    assert InterruptionFrame not in down


def test_eager_end_of_turn_is_wired_on_both_ends() -> None:
    # Flux must report predicted ends of turn, and the aggregator must use them.
    from pipecat.turns.user_stop import EagerUserTurnStopStrategy

    from voice_runtime.pipeline import build_services, without_fallback

    stt, _, _ = build_services(
        without_fallback(CLINIC), {"DEEPGRAM_API_KEY": "x", "ANTHROPIC_API_KEY": "y"}
    )
    assert stt.eager_end_of_turn_enabled
    strategies = user_turn_params(CLINIC).user_turn_strategies
    assert strategies is not None and strategies.stop is not None
    assert isinstance(strategies.stop[0], EagerUserTurnStopStrategy)
