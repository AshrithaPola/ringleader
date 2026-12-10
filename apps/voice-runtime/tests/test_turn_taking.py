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
        without_fallback(CLINIC), {"DEEPGRAM_API_KEY": "x", "GROQ_API_KEY": "y"}
    )
    assert stt.eager_end_of_turn_enabled
    strategies = user_turn_params(CLINIC).user_turn_strategies
    assert strategies is not None and strategies.stop is not None
    assert isinstance(strategies.stop[0], EagerUserTurnStopStrategy)


# -- D78: fillers, yield-only turns, the barge-in log, no-text turns, keyterms ---------------


@pytest.mark.parametrize(
    "fillers", ["Mm-hmm, yeah.", "Yeah, okay.", "Uh-huh, right, right.", "Mhmm. Uhhuh."]
)
def test_two_fillers_still_do_not_interrupt_ava(fillers: str) -> None:
    # Counted as words before D78: "mm-hmm, yeah" was two and cut Ava off.
    down = _downstream([BotStartedSpeakingFrame(), _heard(fillers)])
    assert InterruptionFrame not in down


def test_fillers_plus_one_real_word_are_not_enough_either() -> None:
    assert InterruptionFrame not in _downstream([BotStartedSpeakingFrame(), _heard("yeah, sorry")])
    assert InterruptionFrame in _downstream([BotStartedSpeakingFrame(), _heard("hold on, sorry")])


def test_a_filler_when_ava_is_silent_is_still_a_turn() -> None:
    # "Yeah." answers her question.
    assert UserStartedSpeakingFrame in _downstream([_heard("yeah")])


@pytest.mark.parametrize(
    ("text", "expected"),
    [("Mm-hmm.", 0), ("yeah okay", 0), ("Great. Sorry.", 2), ("wait, that's wrong", 3),
     # Spellings Flux uses (the 20b retest wrote "Mhmm", 2026-12-10)
     ("Mhmm.", 0), ("Mhmm. Uhhuh.", 0), ("mm hmm", 0), ("Mmhmm", 0), ("Uh huh.", 0),
     ("Hmmm, ummm.", 0), ("Mkay.", 0), ("Yea, yup.", 0),
     ("Mhmm, I see.", 2), ("summer umbrella", 2)],
)  # fmt: skip
def test_counted_words(text: str, expected: int) -> None:
    from voice_runtime.turn_taking import counted_words

    assert counted_words(text) == expected


@pytest.mark.parametrize(
    "text", ["Stop. Wait.", "Hold on, sorry.", "Wait a sec.", "Okay, hang on one moment please.",
             # Misheard yield words, with a yield word heard (the 20b retest, 2026-12-10)
             "Stop. We", "Hold on. Old", "Wait, way.", "Mhmm, wait."]
)  # fmt: skip
def test_only_yield(text: str) -> None:
    from voice_runtime.turn_taking import only_yield

    assert only_yield(text)


@pytest.mark.parametrize(
    "text", ["Sorry?", "No.", "Yes, book it.", "Wait, what time was that?", "Stop calling me", "",
             "We.", "Wait, what?", "Wait, we need to reschedule."]
)  # fmt: skip
def test_not_only_yield(text: str) -> None:
    from voice_runtime.turn_taking import only_yield

    assert not only_yield(text)


@pytest.mark.parametrize(
    ("text", "waiting"),
    [
        ("Stop. Wait.", True),
        ("Actually, stop, I need to think.", True),
        ("Hang on, let me find my card.", True),
        ("Wait, that's all, bye.", False),
        ("No, that's it. Goodbye.", False),
        ("Nothing else, thanks.", False),
    ],
)
def test_asks_to_wait(text: str, waiting: bool) -> None:
    from voice_runtime.turn_taking import asks_to_wait

    assert asks_to_wait(text) is waiting


def _decisions(frames: list[Frame]) -> list[dict[str, object]]:
    from loguru import logger

    lines: list[dict[str, object]] = []
    sink = logger.add(lambda m: lines.append({"msg": m.record["message"], **m.record["extra"]}),
                      level="INFO")  # fmt: skip
    try:
        _downstream(frames)
    finally:
        logger.remove(sink)
    return [line for line in lines if str(line["msg"]).startswith("barge-in")]


def test_each_decision_is_logged_with_counts_not_words() -> None:
    from pipecat.frames.frames import TranscriptionFrame

    final = TranscriptionFrame("Mm-hmm.", "caller", "2026-10-30T19:45:00Z")
    kept = _decisions([BotStartedSpeakingFrame(), _heard("Mm-hmm."), final])
    # "Mm-hmm" is one word, "mhm", since filler spellings are rewritten first
    assert kept == [{"msg": "barge-in: Ava kept talking", "why": "fillers", "words": 1,
                     "counted": 0, "min_words": 2}]  # fmt: skip
    cut = _decisions([BotStartedSpeakingFrame(), _heard("Stop.")])
    assert cut[0]["msg"] == "barge-in: Ava interrupted"
    assert cut[0]["why"] == "interrupt_word" and cut[0]["interrupt_word"] == "stop"
    assert "Mm-hmm" not in repr(kept) and "Stop." not in repr(cut)


def test_a_turn_with_no_words_gets_no_model_run() -> None:
    # Pipecat's default ran the LLM with "ask them to repeat" (live: "I'll end the call now").
    assert user_turn_params(CLINIC).empty_user_turn is None


def test_interrupt_words_are_flux_keyterms() -> None:
    from voice_runtime.pipeline import keyterms

    terms = keyterms(CLINIC)
    assert "wait" in terms and "stop" in terms
    assert terms[: len(CLINIC.providers.stt.keywords or [])] == CLINIC.providers.stt.keywords
    assert len(terms) == len(set(terms))
