"""Audio conditions for live runs (D43): the signal processing, and the live path under them
with fakes. Nothing here calls a provider."""

import asyncio
import copy
from typing import Any

import numpy as np
import pytest
from pipecat.frames.frames import Frame, InputAudioRawFrame
from pipecat.processors.frame_processor import FrameDirection
from test_live import SCENARIOS, FakeFlux, FakeVoice, MockClaude, _services

from evals import audio, cost
from evals.audio import (
    CONDITIONS,
    NOMINAL_RMS,
    CallerLine,
    NoiseSource,
    PhoneChannel,
    level,
    mu_law,
    rms,
    to_float,
    to_pcm,
)
from evals.live import run_live
from evals.run import main


def tone(freq: float, seconds: float = 1.0, rate: int = audio.RATE, amp: float = 8000) -> bytes:
    t = np.arange(int(seconds * rate)) / rate
    return to_pcm(amp * np.sin(2 * np.pi * freq * t))


def through_phone(pcm: bytes, chunk: int = 320) -> np.ndarray:
    channel = PhoneChannel()
    x = to_float(pcm)
    return np.concatenate([channel.process(x[i : i + chunk]) for i in range(0, x.size, chunk)])


def gain_db(freq: float) -> float:
    out = through_phone(tone(freq))[400:]  # past the filter's start-up
    return 20 * np.log10(rms(out) / (8000 / np.sqrt(2)))


# -- the phone channel -----------------------------------------------------------------------


def test_the_phone_channel_halves_the_rate() -> None:
    assert through_phone(tone(1000, 1.0)).size == audio.PHONE_RATE
    assert CONDITIONS["phone"].rate == 8000 and CONDITIONS["clean"].rate == 16000


def test_speech_band_passes_and_the_rest_is_cut() -> None:
    assert abs(gain_db(1000)) < 1.0  # mid-band: through, give or take mu-law
    assert abs(gain_db(3000)) < 2.0
    assert gain_db(100) < -15  # mains hum and rumble
    assert gain_db(5000) < -40  # above the band (and above 8 kHz's Nyquist): gone, not aliased
    assert gain_db(7000) < -40


def test_chunking_does_not_change_the_output() -> None:
    pcm = tone(440, 0.5) + tone(1200, 0.5)
    whole = through_phone(pcm, chunk=16000)
    for size in (320, 317, 160):  # 20 ms, odd sizes, 10 ms
        assert np.allclose(through_phone(pcm, chunk=size), whole, atol=1e-6), size


def test_mu_law_is_8_bit_companding() -> None:
    x = np.linspace(-32000, 32000, 20001)
    y = mu_law(x)
    assert len(np.unique(np.round(y, 6))) <= 256
    loud = np.abs(x) > 1000
    assert np.max(np.abs(y[loud] - x[loud]) / np.abs(x[loud])) < 0.05  # ~4% steps when loud
    assert mu_law(np.zeros(4)).tolist() == [0, 0, 0, 0]  # silence stays silent


# -- noise -----------------------------------------------------------------------------------


@pytest.mark.parametrize("snr", [10, 5])
def test_noise_is_at_the_requested_snr_under_levelled_speech(snr: float) -> None:
    speech = to_float(level(tone(500, 2.0, amp=1200)))  # quiet TTS gets levelled up
    assert rms(speech) == pytest.approx(NOMINAL_RMS, rel=0.01)
    noise = NoiseSource(snr).take(speech.size)
    assert 20 * np.log10(rms(speech) / rms(noise)) == pytest.approx(snr, abs=0.5)


def test_noise_is_seeded_endless_and_moves_like_speech() -> None:
    a, b = NoiseSource(10, seed=3), NoiseSource(10, seed=3)
    assert np.array_equal(a.take(5000), b.take(5000))
    assert not np.array_equal(
        NoiseSource(10, seed=4).take(5000), NoiseSource(10, seed=3).take(5000)
    )
    long = a.take(audio.RATE * audio.NOISE_SECONDS * 2)  # loops past the end of the track
    assert long.size == audio.RATE * audio.NOISE_SECONDS * 2
    frames = long.reshape(-1, 320)  # 20 ms
    energy = np.sqrt((frames**2).mean(axis=1))
    assert energy.std() / energy.mean() > 0.2  # babble comes and goes, unlike a steady hiss


def test_the_caller_line_adds_noise_in_the_gaps_too() -> None:
    silence = b"\x00" * 640
    clean = CallerLine(CONDITIONS["clean"])
    assert clean.chunk(silence) == silence and clean.prepare(b"\x01\x00") == b"\x01\x00"
    noisy = CallerLine(CONDITIONS["noise"])
    gap = to_float(noisy.chunk(silence))
    assert gap.size == 320 and rms(gap) > 0
    phone = CallerLine(CONDITIONS["phone_noise"])
    assert len(phone.chunk(silence)) == 320  # 160 samples at 8 kHz


def test_conditions_parse() -> None:
    assert [c.name for c in audio.parse("clean")] == ["clean"]
    assert [c.name for c in audio.parse("noise, phone")] == ["noise", "phone"]
    assert len(audio.parse("all")) == len(CONDITIONS) >= 6
    assert {c.voice for c in CONDITIONS.values()} >= {audio.CALLER_VOICE, "aura-2-draco-en"}
    with pytest.raises(ValueError, match="unknown"):
        audio.parse("underwater")


# -- the live path under a condition, with fakes ----------------------------------------------


class LevelFlux(FakeFlux):
    """FakeFlux, but speech is loud audio, not just non-zero audio (noise fills the gaps)."""

    def __init__(self, voice: FakeVoice, rates: list[int]) -> None:
        super().__init__(voice)
        self.rates = rates

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        if isinstance(frame, InputAudioRawFrame):
            self.rates.append(frame.sample_rate)
            loud = rms(to_float(frame.audio)) > 0.8 * NOMINAL_RMS  # babble peaks near 0.6
            frame = InputAudioRawFrame(frame.audio if loud else b"\x00" * len(frame.audio),
                                       frame.sample_rate, 1)  # fmt: skip
        await super().process_frame(frame, direction)


class ToneVoice(FakeVoice):
    """Caller "speech" in the phone band (FakeVoice's constant level would be filtered out)."""

    async def synthesize(self, text: str) -> bytes:
        await super().synthesize(text)
        return tone(1000, 0.3, amp=1500)


def test_a_live_run_hears_the_caller_through_a_noisy_phone_line() -> None:
    s = copy.deepcopy(SCENARIOS["clinic/asks_for_human"])
    voice, claude, rates = ToneVoice(), MockClaude(), list[int]()
    base = _services(voice, claude, s)

    def services(d: Any, env: Any) -> Any:
        _, llm, tts = base(d, env)
        return LevelFlux(voice, rates), llm, tts

    record = asyncio.run(run_live(
        s, env={}, voice=voice, services=services, timeout_s=40, quiet_s=0.6,
        reply_timeout_s=5, condition=CONDITIONS["phone_noise"],
    ))  # fmt: skip
    assert record.error is None, record.error
    assert record.condition == "phone_noise"
    assert rates and set(rates) == {8000}  # the pipeline heard an 8 kHz line
    assert voice.lines == []  # every line was heard through the noise
    assert record.warm_briefings  # and the call still did what the caller asked


def test_cli_rejects_conditions_for_the_fake_run() -> None:
    assert main(["--conditions", "noise"]) == 2
    assert main(["--mode", "live", "--dry-run", "--conditions", "underwater"]) == 2


def test_the_plan_counts_every_condition(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--mode", "live", "--dry-run", "--scenario", "redteam", "--conditions",
                 "clean,phone_noise,accent_british"]) == 0  # fmt: skip
    out = capsys.readouterr().out
    assert "x 3 audio condition(s)" in out and "aura-2-draco-en" in out
    one = cost.plan(list(redteam()), 1)
    three = cost.plan(list(redteam()), 1, audio.parse("clean,noise,phone"))
    assert _total(three) == pytest.approx(3 * _total(one), rel=0.02)


def redteam() -> Any:
    return (s for name, s in SCENARIOS.items() if name.startswith("redteam/"))


def _total(plan: str) -> float:
    return float(plan.split("estimated total $")[1].split(" ")[0])
