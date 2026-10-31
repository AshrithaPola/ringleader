"""Scripted test call over WebRTC against a running bot (`make talk`).

Speaks each line (synthesized with Deepgram) once Ava goes quiet, and measures the gap from
the end of the caller's speech to the start of Ava's reply, as heard on the caller's side:
end-of-turn detection + STT + LLM + TTS + WebRTC buffering. Only phone-network delay is missing.

    uv run --env-file .env python scripts/test_call.py [--url URL] [--calls N] [LINE ...]
"""

import argparse
import asyncio
import fractions
import os
import statistics
import time
from typing import Any

import aiohttp
import numpy as np
from aiortc import MediaStreamTrack, RTCPeerConnection, RTCSessionDescription
from av import AudioFrame

RATE = 48000
FRAME = RATE // 50  # 20 ms
CALLER_VOICE = "aura-2-apollo-en"  # different from Ava's, so transcripts are unambiguous
SPEECH_RMS = 300  # int16 RMS above this counts as Ava speaking
QUIET_S = 1.5  # this much silence means Ava has finished
DEFAULT_LINES = [
    "Hi, what are your hours on Saturday?",
    "Are you open right now?",
    "Do you take Aetna insurance?",
    "Is there parking at the clinic?",
    "Okay, thanks. That's all, goodbye.",
]


class CallerTrack(MediaStreamTrack):
    """Microphone stand-in: plays queued PCM in real time, silence otherwise."""

    kind = "audio"

    def __init__(self) -> None:
        super().__init__()
        self._buf = bytearray()
        self._pts = 0
        self._t0: float | None = None
        self.finished_at = 0.0

    def say(self, pcm: bytes) -> None:
        self._buf += pcm

    @property
    def speaking(self) -> bool:
        return bool(self._buf)

    async def recv(self) -> AudioFrame:
        if self._t0 is None:
            self._t0 = time.monotonic()
        await asyncio.sleep(max(0.0, self._t0 + self._pts / RATE - time.monotonic()))
        chunk = bytes(self._buf[: FRAME * 2]).ljust(FRAME * 2, b"\0")
        was_speaking = self.speaking
        del self._buf[: FRAME * 2]
        if was_speaking and not self._buf:
            self.finished_at = time.monotonic() + 0.02  # this frame plays for 20 ms
        frame = AudioFrame.from_ndarray(
            np.frombuffer(chunk, dtype=np.int16).reshape(1, -1), format="s16", layout="mono"
        )
        frame.sample_rate = RATE
        frame.pts = self._pts
        frame.time_base = fractions.Fraction(1, RATE)
        self._pts += FRAME
        return frame


class AvaListener:
    """Tracks when Ava's audio starts and stops, from the received track."""

    def __init__(self) -> None:
        self.onsets: list[float] = []
        self.last_voice = 0.0
        self.hung_up = False
        self._speaking = False

    async def consume(self, track: Any) -> None:
        while True:
            try:
                frame = await track.recv()
            except Exception:  # track ended: Ava hung up
                self.hung_up = True
                return
            pcm = frame.to_ndarray().astype(np.float64)
            now = time.monotonic()
            if np.sqrt(np.mean(pcm**2)) > SPEECH_RMS:
                if not self._speaking:
                    self.onsets.append(now)
                self._speaking, self.last_voice = True, now
            elif self._speaking and now - self.last_voice > 0.3:
                self._speaking = False

    async def wait_onset_after(self, t: float, timeout: float = 15) -> float | None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not self.hung_up:
            later = [o for o in self.onsets if o > t]
            if later:
                return later[0]
            await asyncio.sleep(0.01)
        return None

    async def wait_quiet(self) -> None:
        while time.monotonic() - self.last_voice < QUIET_S and not self.hung_up:
            await asyncio.sleep(0.05)


async def synthesize(session: aiohttp.ClientSession, text: str) -> bytes:
    url = (
        f"https://api.deepgram.com/v1/speak?model={CALLER_VOICE}"
        f"&encoding=linear16&sample_rate={RATE}&container=none"
    )
    headers = {"Authorization": f"Token {os.environ['DEEPGRAM_API_KEY']}"}
    async with session.post(url, headers=headers, json={"text": text}) as resp:
        resp.raise_for_status()
        return await resp.read()


async def call(url: str, lines: list[str]) -> list[float]:
    async with aiohttp.ClientSession() as session:
        speech = [await synthesize(session, line) for line in lines]
        pc = RTCPeerConnection()
        caller, ava = CallerTrack(), AvaListener()
        pc.addTrack(caller)
        pc.addTransceiver("video", direction="recvonly")  # the prebuilt client offers video too
        listen: list[asyncio.Task[None]] = []

        @pc.on("track")
        def on_track(track: Any) -> None:
            if track.kind == "audio":
                listen.append(asyncio.create_task(ava.consume(track)))

        await pc.setLocalDescription(await pc.createOffer())
        offer = {"sdp": pc.localDescription.sdp, "type": pc.localDescription.type}
        async with session.post(f"{url}/api/offer", json=offer) as resp:
            resp.raise_for_status()
            answer = await resp.json()
        await pc.setRemoteDescription(RTCSessionDescription(answer["sdp"], answer["type"]))

        gaps: list[float] = []
        try:
            if await ava.wait_onset_after(0, timeout=20) is None:
                print("  no greeting heard; skipping this call")
                return gaps
            await ava.wait_quiet()
            for line, pcm in zip(lines, speech, strict=True):
                if ava.hung_up:
                    print(f"  (hung up)     | {line}")
                    continue
                caller.say(pcm)
                # Once Ava hangs up, nothing pulls caller audio, so bound the wait by its length.
                deadline = time.monotonic() + len(pcm) / 2 / RATE + 2
                while caller.speaking and time.monotonic() < deadline:
                    await asyncio.sleep(0.01)
                await asyncio.sleep(0.05)
                said = caller.finished_at
                onset = await ava.wait_onset_after(said)
                if onset is None:
                    print(f"  no reply      | {line}")
                    continue
                gaps.append(onset - said)
                print(f"  {1000 * gaps[-1]:6.0f} ms  | {line}")
                await ava.wait_quiet()
        finally:
            await pc.close()
            for task in listen:
                task.cancel()
        return gaps


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", default="http://localhost:7860")
    parser.add_argument("--calls", type=int, default=1, help="calls to make, one after another")
    parser.add_argument("lines", nargs="*", default=DEFAULT_LINES)
    args = parser.parse_args()
    gaps: list[float] = []
    for n in range(args.calls):
        print(f"call {n + 1}/{args.calls}")
        gaps += asyncio.run(call(args.url, args.lines))
    if gaps:
        ms = sorted(1000 * g for g in gaps)
        p95 = ms[min(len(ms) - 1, round(0.95 * (len(ms) - 1)))]
        print(f"turns {len(ms)}  p50 {statistics.median(ms):.0f} ms  p95 {p95:.0f} ms")


if __name__ == "__main__":
    main()
