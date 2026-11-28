import asyncio
from pathlib import Path

import pytest

from voice_runtime import pipeline
from voice_runtime.config import load_deployment
from voice_runtime.pipeline import build_services, without_fallback
from voice_runtime.tts_text import ClauseFirstTextAggregator


async def _speak(agg: ClauseFirstTextAggregator, reply: str) -> list[str]:
    out = []
    for i in range(0, len(reply), 3):  # LLM tokens arrive a few characters at a time
        out += [a.text async for a in agg.aggregate(reply[i : i + 3])]
    if (rest := await agg.flush()) and rest.text:
        out.append(rest.text)
    return out


def _chunks(reply: str) -> list[str]:
    return asyncio.run(_speak(ClauseFirstTextAggregator(), reply))


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (
            "Yes, we accept Aetna, along with Blue Cross. Please bring your card.",
            ["Yes,", "we accept Aetna, along with Blue Cross.", "Please bring your card."],
        ),
        ("Sure. Can I have your name?", ["Sure.", "Can I have your name?"]),
        # Not clause breaks: a time, a number, an abbreviation's lookahead.
        ("We're open 8:00 AM to 5:00 PM today.", ["We're open 8:00 AM to 5:00 PM today."]),
        ("That's 1,000 steps away.", ["That's 1,000 steps away."]),
        (
            "Dr. Okafor, Dr. Ramirez and Dr. Lindqvist.",
            ["Dr. Okafor, Dr. Ramirez and Dr. Lindqvist."],
        ),
    ],
)
def test_first_clause_goes_early(reply: str, expected: list[str]) -> None:
    assert _chunks(reply) == expected


def test_every_reply_gets_an_early_clause() -> None:
    async def two_replies() -> list[list[str]]:
        agg = ClauseFirstTextAggregator()
        return [
            await _speak(agg, "Okay, done. Thanks."),
            await _speak(agg, "No, sorry, not today."),
        ]

    assert asyncio.run(two_replies()) == [
        ["Okay,", "done.", "Thanks."],
        ["No,", "sorry, not today."],
    ]


def test_interruption_rearms_the_early_clause() -> None:
    async def interrupted() -> list[str]:
        agg = ClauseFirstTextAggregator()
        _ = [a async for a in agg.aggregate("Well")]
        await agg.handle_interruption()
        return await _speak(agg, "Sure, go ahead.")

    assert asyncio.run(interrupted()) == ["Sure,", "go ahead."]


def test_pipeline_installs_it(monkeypatch: pytest.MonkeyPatch) -> None:
    # Pins a private Pipecat attribute; fails loudly if an upgrade moves it.
    monkeypatch.setattr(pipeline, "TTS_START_AT_CLAUSE", True)
    d = load_deployment(Path(__file__).parents[3] / "deployments/clinic-demo/deployment.yaml")
    _, _, tts = build_services(
        without_fallback(d), {"DEEPGRAM_API_KEY": "x", "ANTHROPIC_API_KEY": "y"}
    )
    assert isinstance(tts._text_aggregator, ClauseFirstTextAggregator)
