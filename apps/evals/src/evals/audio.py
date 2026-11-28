"""Audio conditions for live eval runs (D43): the caller as a real line would deliver them.

Each condition changes how the synthesized caller reaches the pipeline:

- **noise**: café-style babble under the caller, the whole call long (in the gaps too, which
  is what tests turn detection), at a fixed signal-to-noise ratio. Every caller line is first
  levelled to NOMINAL_RMS, so the ratio is exact.
- **phone**: the phone channel. Band-limited to 300-3400 Hz, resampled to 8 kHz, companded
  with G.711 mu-law (8 bits), and fed to a pipeline built for an 8 kHz line, as on a Twilio
  call.
- **accent**: a different Deepgram Aura-2 voice for the caller (the voice names are on
  LIVE_VERIFICATION step 3, to check against Deepgram's current list before the run).

Everything here is deterministic numpy (seeded noise), so CI tests it without a provider;
only the live run that uses it needs keys.
"""

from dataclasses import dataclass

import numpy as np

RATE = 16000  # the synthesized caller and the microphone
PHONE_RATE = 8000
NOMINAL_RMS = 3000.0  # int16, about -21 dBFS
CALLER_VOICE = "aura-2-apollo-en"  # the default caller voice, not the agent's
NOISE_SECONDS = 10  # the babble loop
TAPS = 129  # the phone band filter, at 16 kHz
MU = 255.0


@dataclass(frozen=True)
class Condition:
    name: str
    description: str
    voice: str = CALLER_VOICE
    snr_db: float | None = None  # background noise, if any
    phone: bool = False  # the 8 kHz phone channel

    @property
    def rate(self) -> int:
        """The rate the pipeline hears the caller at."""
        return PHONE_RATE if self.phone else RATE


CONDITIONS: dict[str, Condition] = {
    c.name: c
    for c in [
        Condition("clean", "studio-clean synthesized caller at 16 kHz"),
        Condition("noise", "cafe babble at 10 dB SNR", snr_db=10),
        Condition("loud_noise", "cafe babble at 5 dB SNR", snr_db=5),
        Condition("phone", "phone channel: 300-3400 Hz, 8 kHz, mu-law", phone=True),
        Condition(
            "phone_noise", "phone channel with cafe babble at 10 dB SNR", snr_db=10, phone=True
        ),
        Condition("accent_british", "British English caller voice", voice="aura-2-draco-en"),
        Condition(
            "accent_australian", "Australian English caller voice", voice="aura-2-hyperion-en"
        ),
        Condition("accent_filipino", "Filipino English caller voice", voice="aura-2-amalthea-en"),
    ]
}


def parse(spec: str) -> list[Condition]:
    """`clean`, `noise,phone`, or `all`."""
    names = list(CONDITIONS) if spec == "all" else [n.strip() for n in spec.split(",") if n.strip()]
    unknown = [n for n in names if n not in CONDITIONS]
    if unknown:
        raise ValueError(f"unknown condition(s) {unknown}; known: {', '.join(CONDITIONS)}")
    return [CONDITIONS[n] for n in names]


# -- helpers ---------------------------------------------------------------------------------


def to_float(pcm: bytes) -> np.ndarray:
    return np.frombuffer(pcm, dtype="<i2").astype(np.float64)


def to_pcm(samples: np.ndarray) -> bytes:
    return np.clip(np.round(samples), -32768, 32767).astype("<i2").tobytes()


def rms(samples: np.ndarray) -> float:
    return float(np.sqrt(np.mean(samples**2))) if samples.size else 0.0


def level(pcm: bytes, target: float = NOMINAL_RMS) -> bytes:
    """Scale a caller line to the nominal speech level (silence stays silence)."""
    x = to_float(pcm)
    r = rms(x)
    return pcm if r == 0 else to_pcm(x * (target / r))


# -- noise -----------------------------------------------------------------------------------


def babble(seconds: float, seed: int, rate: int = RATE) -> np.ndarray:
    """Café-style babble with unit RMS: speech-band noise from six "talkers", each switching on
    and off at syllable rate, over a pink-noise room tone. Not speech, so STT can't transcribe
    it, but it moves like speech, which is what makes it hard for turn detection."""
    rng = np.random.default_rng(seed)
    n = int(seconds * rate)
    freqs = np.fft.rfftfreq(n, 1 / rate)
    shape = np.where(freqs > 0, 1 / np.sqrt(np.maximum(freqs, 1.0)), 0.0)  # pink
    room = np.fft.irfft(np.fft.rfft(rng.standard_normal(n)) * shape, n)
    speech_band = np.where((freqs > 200) & (freqs < 4000), shape, 0.0)
    t = np.arange(n) / rate
    talkers = np.zeros(n)
    for _ in range(6):
        voice = np.fft.irfft(np.fft.rfft(rng.standard_normal(n)) * speech_band, n)
        syllables = 0.5 + 0.5 * np.sin(2 * np.pi * rng.uniform(3, 6) * t + rng.uniform(0, 6.3))
        talkers += voice / (rms(voice) or 1) * syllables**2
    out = talkers / (rms(talkers) or 1) + 0.3 * room / (rms(room) or 1)
    return out / rms(out)


class NoiseSource:
    """An endless, seeded babble track at the level that gives `snr_db` under nominal speech."""

    def __init__(self, snr_db: float, seed: int = 7, rate: int = RATE) -> None:
        self.target_rms = NOMINAL_RMS / 10 ** (snr_db / 20)
        self.track = babble(NOISE_SECONDS, seed, rate) * self.target_rms
        self.pos = 0

    def take(self, n: int) -> np.ndarray:
        out = np.empty(n)
        filled = 0
        while filled < n:
            step = min(n - filled, self.track.size - self.pos)
            out[filled : filled + step] = self.track[self.pos : self.pos + step]
            filled += step
            self.pos = (self.pos + step) % self.track.size
        return out


# -- the phone channel -----------------------------------------------------------------------


def _band_filter(low: float = 300.0, high: float = 3400.0, rate: int = RATE) -> np.ndarray:
    """A windowed-sinc band-pass FIR (Blackman), which also serves as the anti-alias filter."""
    n = np.arange(TAPS) - (TAPS - 1) / 2

    def lowpass(cut: float) -> np.ndarray:
        return np.asarray(2 * cut / rate * np.sinc(2 * cut / rate * n))

    return np.asarray((lowpass(high) - lowpass(low)) * np.blackman(TAPS))


def mu_law(samples: np.ndarray) -> np.ndarray:
    """G.711-style mu-law: compand to 8 bits and back, as the phone network does."""
    x = np.clip(samples / 32768.0, -1.0, 1.0)
    y = np.sign(x) * np.log1p(MU * np.abs(x)) / np.log1p(MU)
    q = np.round(y * 127) / 127  # 8 bits: sign + 7
    return np.asarray(np.sign(q) * np.expm1(np.abs(q) * np.log1p(MU)) / MU * 32768.0)


class PhoneChannel:
    """16 kHz in, 8 kHz phone audio out, chunk by chunk (the filter keeps its state)."""

    def __init__(self) -> None:
        self.taps = _band_filter()
        self.history = np.zeros(TAPS - 1)
        self.phase = 0  # keeps decimation aligned across odd-length chunks

    def process(self, samples: np.ndarray) -> np.ndarray:
        x = np.concatenate([self.history, samples])
        filtered = np.convolve(x, self.taps, mode="valid")  # one output per new input sample
        self.history = x[-(TAPS - 1) :]
        decimated = filtered[self.phase :: 2]
        self.phase = (self.phase + samples.size) % 2
        return mu_law(decimated)


class CallerLine:
    """What the microphone sends each 20 ms: the caller's speech (if any) plus the condition's
    noise, through the phone channel if there is one. Returns PCM at `condition.rate`."""

    def __init__(self, condition: Condition, seed: int = 7) -> None:
        self.condition = condition
        self.noise = NoiseSource(condition.snr_db, seed) if condition.snr_db is not None else None
        self.channel = PhoneChannel() if condition.phone else None

    def prepare(self, speech: bytes) -> bytes:
        """A synthesized line, before it is queued: levelled when the SNR must be exact."""
        return level(speech) if self.noise else speech

    def chunk(self, pcm16k: bytes) -> bytes:
        if not self.noise and not self.channel:
            return pcm16k
        x = to_float(pcm16k)
        if self.noise:
            x = x + self.noise.take(x.size)
        if self.channel:
            x = self.channel.process(x)
        return to_pcm(x)
