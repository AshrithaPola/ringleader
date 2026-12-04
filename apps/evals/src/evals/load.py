"""Load test (D44): N concurrent fake phone calls against a real server process.

    uv run --env-file .env python -m evals.load --calls 1,10,25,50        # needs make up && make seed
    uv run python -m evals.load --calls 1,10 --gateway none              # no gateway, talk only
    uv run --env-file .env python -m evals.load --calls 10 --drain       # also SIGTERM mid-call

What is real: the voice runtime's web server in its own process (`create_app`, the Twilio
media-stream route, the websocket transport and mu-law serializer, the pipeline, the
conversation graph, the output guardrail, the drain-aware server) and, by default, the tool
gateway and Postgres from `make up`. What is fake: Flux, Claude and Aura, replaced by stand-ins
with realistic delays (an end-of-turn wait, time to first token, time to first audio byte), and
the callers, which are websocket clients speaking Twilio's media-stream protocol at real-time
pace (20 ms frames).

Each call: greeting; "I'd like to check my appointments" (-> start_verification); the seeded
patient's name and birth date (-> verify_caller and find_patient_appointments on the gateway,
plus lookup_caller at call start); "that's all" (-> a goodbye); hang up. Per load level it
reports time to first audio as the caller hears it (end of their speech to first audio back,
which includes the fake end-of-turn wait) and as production measures it (the latency
observer's `ttfa`: final transcript to first audio), gateway latency per call as the runtime
waits for it, the server's event-loop lag and its CPU use.

Nothing here calls a provider. Results depend on the machine; DECISIONS D44 and the README
record a run and what it means for capacity per instance.
"""

import argparse
import asyncio
import base64
import contextlib
import json
import math
import os
import random
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import websockets
from twilio.request_validator import RequestValidator

REPO = Path(__file__).resolve().parents[4]
DEPLOYMENT = REPO / "deployments/clinic-demo/deployment.yaml"
SID, TOKEN = "AC" + "0" * 32, "load-test-auth-token"
PUBLIC = "https://load.example.test"
NUMBER = "+12025550100"
FRAME_S = 0.02
FRAME_SAMPLES = 160  # 20 ms at 8 kHz
QUIET_S = 1.5  # the agent is done once no audio has arrived for this long
REPLY_TIMEOUT_S = 20.0
CHARS_PER_SECOND = 15


@dataclass(frozen=True)
class Delays:
    """The fake providers' timings, roughly what the real ones measured (D17, D33)."""

    endpoint_ms: float = 300  # Flux: caller silence before it ends the turn
    llm_ttft_ms: float = 350  # Claude: request to first token
    llm_jitter_ms: float = 100  # +/- uniform
    tts_ttfb_ms: float = 150  # Aura: text to first audio
    speech_cps: float = CHARS_PER_SECOND  # how fast the fake voice speaks (tests speed it up)


# -- G.711 mu-law, for the callers' audio ----------------------------------------------------


def ulaw_encode(samples: np.ndarray) -> bytes:
    """16-bit linear PCM to G.711 mu-law bytes (the standard bit layout Twilio uses)."""
    x = np.clip(samples.astype(np.int32), -32635, 32635)
    sign = (x < 0).astype(np.int32)
    mag = np.abs(x) + 0x84
    exponent = np.clip(np.floor(np.log2(mag)).astype(np.int32) - 7, 0, 7)
    mantissa = (mag >> (exponent + 3)) & 0x0F
    return bytes((~((sign << 7) | (exponent << 4) | mantissa) & 0xFF).astype(np.uint8).tobytes())


SILENCE = ulaw_encode(np.zeros(FRAME_SAMPLES))
SPEECH = ulaw_encode(8000 * np.sin(2 * np.pi * 1000 * np.arange(FRAME_SAMPLES) / 8000))


# -- the server process: the real app with fake providers ------------------------------------


def _server_main(args: argparse.Namespace) -> None:
    """`python -m evals.load serve`: the real server, fake providers. Logs JSON to stdout."""
    import uvicorn
    from fastapi import FastAPI

    from evals.load_fakes import LoadServices, NoClip, loop_lag_sampler
    from voice_runtime.config import load_deployment
    from voice_runtime.drain import DrainingServer
    from voice_runtime.gateway import GatewaySettings
    from voice_runtime.knowledge import HashEmbedder
    from voice_runtime.observability import configure_logging
    from voice_runtime.phone import TwilioSettings
    from voice_runtime.server import create_app

    configure_logging("INFO")
    d = load_deployment(DEPLOYMENT)
    delays = Delays(
        args.endpoint_ms, args.llm_ttft_ms, args.llm_jitter_ms, args.tts_ttfb_ms, args.speech_cps
    )
    patient = (args.patient_name, args.patient_dob)
    gateway = None
    env: dict[str, str] = {}
    if args.gateway != "none":
        env = {
            "TOOL_GATEWAY_URL": args.gateway,
            "TOOL_GATEWAY_TOKEN": os.environ["TOOL_GATEWAY_TOKEN"],
        }
        gateway = GatewaySettings.from_env(env)
    elif d.tools.enabled:
        d = d.model_copy(update={"flow": None})  # no gateway: the agent only talks
    app: FastAPI = create_app(
        d, env, twilio=TwilioSettings(SID, TOKEN, PUBLIC, NUMBER),
        services=LoadServices(delays, patient), clip=NoClip(d), gateway=gateway,
        embedder=HashEmbedder(),
    )  # fmt: skip
    stats = loop_lag_sampler()

    @app.get("/load-stats")
    async def load_stats(reset: bool = False) -> dict[str, float]:
        return stats.read(reset=reset)

    config = uvicorn.Config(app, host=args.host, port=args.port, access_log=False,
                            log_level="warning")  # fmt: skip
    DrainingServer(config, app.state.calls, args.drain_timeout_s).run()


@dataclass
class ServerProcess:
    proc: subprocess.Popen[str]
    port: int
    lines: list[tuple[float, dict[str, Any]]] = field(default_factory=list)

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def logs_between(self, start: float, end: float, msg: str) -> list[dict[str, Any]]:
        return [line for t, line in self.lines if start <= t <= end and line.get("msg") == msg]

    def errors_between(self, start: float, end: float) -> list[dict[str, Any]]:
        # The fake LLM sets no model settings, which Pipecat logs as an error once per call.
        return [line for t, line in self.lines if start <= t <= end
                and line.get("level") in {"ERROR", "CRITICAL"}
                and line.get("logger") != "pipecat.services.settings"]  # fmt: skip


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def start_server(
    *, gateway: str, patient: tuple[str, str], delays: Delays, drain_timeout_s: float = 300,
    env: Mapping[str, str] | None = None,
) -> ServerProcess:  # fmt: skip
    port = _free_port()
    cmd = [sys.executable, "-m", "evals.load", "serve", "--port", str(port), "--gateway", gateway,
           "--patient-name", patient[0], "--patient-dob", patient[1],
           "--endpoint-ms", str(delays.endpoint_ms), "--llm-ttft-ms", str(delays.llm_ttft_ms),
           "--llm-jitter-ms", str(delays.llm_jitter_ms), "--tts-ttfb-ms", str(delays.tts_ttfb_ms),
           "--speech-cps", str(delays.speech_cps),
           "--drain-timeout-s", str(drain_timeout_s)]  # fmt: skip
    child_env = dict(env if env is not None else os.environ)
    for k in ("DATABASE_URL", "TEMPORAL_ADDRESS", "OTEL_EXPORTER_OTLP_ENDPOINT", "LOKI_URL"):
        child_env.pop(k, None)  # load-test calls stay out of the database, workflows and traces
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            env=child_env)  # fmt: skip
    server = ServerProcess(proc, port)

    def read() -> None:
        assert proc.stdout is not None
        for raw in proc.stdout:
            with contextlib.suppress(ValueError):
                server.lines.append((time.monotonic(), json.loads(raw)))

    threading.Thread(target=read, daemon=True).start()
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"load server exited with {proc.returncode}")
        with contextlib.suppress(httpx.HTTPError):
            if httpx.get(f"{server.base}/healthz", timeout=1).status_code == 200:
                return server
        time.sleep(0.2)
    proc.kill()
    raise RuntimeError("load server did not start")


# -- the callers ------------------------------------------------------------------------------


def caller_lines(patient: tuple[str, str]) -> list[str]:
    name, dob = patient
    return ["Hi, I'd like to check my appointments.", f"It's {name}, born {dob}.",
            "Thanks, that's all."]  # fmt: skip


@dataclass
class CallResult:
    ttfa_ms: list[float] = field(default_factory=list)  # caller stopped -> first audio back
    lines: int = 0
    error: str | None = None
    started: float = 0.0
    ended: float = 0.0


def _start_message(call_sid: str, caller: str) -> dict[str, Any]:
    from voice_runtime.phone import stream_token

    token = stream_token(TOKEN, call_sid, int(time.time()) + 120, caller)
    start = {"accountSid": SID, "streamSid": f"MZ{call_sid[2:]}", "callSid": call_sid,
             "tracks": ["inbound"],
             "mediaFormat": {"encoding": "audio/x-mulaw", "sampleRate": 8000, "channels": 1},
             "customParameters": {"token": token, "caller": caller}}  # fmt: skip
    return {"event": "start", "streamSid": start["streamSid"], "start": start}


async def one_call(base: str, lines: list[str], caller: str) -> CallResult:
    """One caller, start to hang-up, at real-time pace."""
    result = CallResult(started=time.monotonic())
    call_sid = "CA" + uuid.uuid4().hex
    url = base.replace("http", "ws", 1) + "/twilio/stream"  # https -> wss
    state = {"speech": 0, "last_audio": 0.0, "audio_count": 0}
    try:
        async with websockets.connect(url, max_size=None) as ws:
            await ws.send(
                json.dumps({"event": "connected", "protocol": "Call", "version": "1.0.0"})
            )
            start = _start_message(call_sid, caller)
            await ws.send(json.dumps(start))
            sid = start["streamSid"]

            async def receive() -> None:
                async for raw in ws:
                    message = json.loads(raw)
                    if message.get("event") == "media":
                        state["last_audio"] = time.monotonic()
                        state["audio_count"] += 1

            async def send() -> None:
                n, t0 = 0, time.monotonic()
                while True:
                    payload = SPEECH if state["speech"] > 0 else SILENCE
                    state["speech"] = max(0, state["speech"] - 1)
                    media = {"track": "inbound", "chunk": str(n), "timestamp": str(n * 20),
                             "payload": base64.b64encode(payload).decode()}  # fmt: skip
                    await ws.send(json.dumps({"event": "media", "streamSid": sid, "media": media}))
                    n += 1
                    await asyncio.sleep(max(0.0, t0 + n * FRAME_S - time.monotonic()))

            receiver, sender = asyncio.create_task(receive()), asyncio.create_task(send())
            try:
                await _until(lambda: state["audio_count"] > 0, REPLY_TIMEOUT_S, "no greeting")
                await _until(lambda: _quiet(state), REPLY_TIMEOUT_S, "greeting never ended")
                for text in lines:
                    frames = max(40, int(len(text) / CHARS_PER_SECOND / FRAME_S))
                    state["speech"] = frames
                    await _until(lambda: state["speech"] == 0, frames * FRAME_S + 5, "send stalled")
                    spoke_at, heard = time.monotonic(), state["audio_count"]
                    await _until(lambda h=heard: state["audio_count"] > h, REPLY_TIMEOUT_S,
                                 "no reply")  # fmt: skip
                    result.ttfa_ms.append((_first_audio_after(state, spoke_at)) * 1000)
                    await _until(lambda: _quiet(state), REPLY_TIMEOUT_S, "reply never ended")
                    result.lines += 1
                await ws.send(json.dumps({"event": "stop", "streamSid": sid,
                                          "stop": {"callSid": call_sid}}))  # fmt: skip
            finally:
                sender.cancel()
                receiver.cancel()
    except Exception as e:  # one failed call is a result, not a crash
        result.error = f"{type(e).__name__}: {e}"[:200]
    result.ended = time.monotonic()
    return result


def _quiet(state: dict[str, Any]) -> bool:
    return time.monotonic() - float(state["last_audio"]) > QUIET_S


def _first_audio_after(state: dict[str, Any], spoke_at: float) -> float:
    # last_audio was just set by the first new frame (the wait polls every 5 ms).
    return max(0.0, float(state["last_audio"]) - spoke_at)


async def _until(cond: Any, timeout_s: float, what: str) -> None:
    deadline = time.monotonic() + timeout_s
    while not cond():
        if time.monotonic() > deadline:
            raise TimeoutError(what)
        await asyncio.sleep(0.005)


# -- a level: N concurrent calls ------------------------------------------------------------


def pct(values: list[float], q: float) -> float:
    if not values:
        return float("nan")
    ordered = sorted(values)
    return ordered[
        min(len(ordered) - 1, max(0, math.ceil(q / 100 * len(ordered)) - 1))
    ]  # nearest rank


@dataclass
class Level:
    calls: int
    ok: int
    failed: list[str]
    client_ttfa: list[float]
    pipeline_ttfa: list[float]
    gateway_ms: list[float]
    lag_p99_ms: float
    lag_max_ms: float
    cpu_pct: float
    server_errors: int
    seconds: float
    client_lag_p99_ms: float = 0.0  # the callers' own loop: if high, the client was the limit

    def row(self) -> str:
        def three(v: list[float]) -> str:
            return " / ".join(f"{pct(v, q):.0f}" for q in (50, 95, 99)) if v else "-"

        return (f"| {self.calls} | {self.ok}/{self.calls} | {three(self.client_ttfa)} | "
                f"{three(self.pipeline_ttfa)} | {three(self.gateway_ms)} | "
                f"{self.lag_p99_ms:.0f} / {self.lag_max_ms:.0f} | {self.cpu_pct:.0f}% | "
                f"{self.server_errors} | {self.client_lag_p99_ms:.0f} |")  # fmt: skip


HEADER = (
    "| concurrent calls | completed | TTFA heard by caller p50 / p95 / p99 (ms) "
    "| TTFA pipeline p50 / p95 / p99 (ms) | gateway p50 / p95 / p99 (ms) "
    "| server loop lag p99 / max (ms) | server CPU | server errors | client loop lag p99 (ms) |\n"
    "|---|---|---|---|---|---|---|---|---|"
)


async def run_level(
    server: ServerProcess, n: int, lines: list[str], ramp_s: float, caller: str
) -> Level:
    async with httpx.AsyncClient() as http:
        await http.get(f"{server.base}/load-stats", params={"reset": "true"})
        start = time.monotonic()

        async def staggered(i: int) -> CallResult:
            await asyncio.sleep(ramp_s * i / max(1, n))
            return await one_call(server.base, lines, caller)

        lag: list[float] = []
        sampler = asyncio.create_task(_sample_lag(lag))
        results = await asyncio.gather(*(staggered(i) for i in range(n)))
        end = time.monotonic()
        sampler.cancel()
        await asyncio.sleep(0.5)  # the last log lines
        stats = (await http.get(f"{server.base}/load-stats")).json()
    ok = [r for r in results if r.error is None and r.lines == len(lines)]
    timings = server.logs_between(start, end + 0.5, "turn timing")
    tools = server.logs_between(start, end + 0.5, "tool call")
    return Level(
        calls=n, ok=len(ok), failed=[r.error or f"{r.lines} lines" for r in results if r not in ok],
        client_ttfa=[ms for r in ok for ms in r.ttfa_ms],
        pipeline_ttfa=[float(t["ttfa_ms"]) for t in timings if "ttfa_ms" in t],
        gateway_ms=[float(t["ms"]) for t in tools if "ms" in t],
        lag_p99_ms=stats["lag_p99_ms"], lag_max_ms=stats["lag_max_ms"],
        cpu_pct=stats["cpu_pct"], server_errors=len(server.errors_between(start, end)),
        seconds=end - start, client_lag_p99_ms=pct(lag, 99) if lag else 0.0,
    )  # fmt: skip


async def _sample_lag(out: list[float]) -> None:
    while True:
        t = time.monotonic()
        await asyncio.sleep(0.01)
        out.append(max(0.0, time.monotonic() - t - 0.01) * 1000)


# -- graceful shutdown under load ------------------------------------------------------------


@dataclass
class DrainResult:
    calls: int
    finished: int
    health_status: int
    new_call_refused: bool
    exit_code: int | None
    exit_after_last_call_s: float

    def ok(self) -> bool:
        return (self.finished == self.calls and self.health_status == 503
                and self.new_call_refused and self.exit_code == 0)  # fmt: skip


async def run_drain(server: ServerProcess, n: int, lines: list[str], caller: str,
                    after_s: float = 4.0) -> DrainResult:  # fmt: skip
    """SIGTERM while n calls are mid-conversation: they must all finish, a new call must be
    refused, health must say draining, and the process must exit by itself afterwards."""
    tasks = [asyncio.create_task(one_call(server.base, lines, caller)) for _ in range(n)]
    await asyncio.sleep(after_s)
    server.proc.send_signal(signal.SIGTERM)
    await asyncio.sleep(0.3)
    async with httpx.AsyncClient() as http:
        health = await http.get(f"{server.base}/healthz")
        form = {"CallSid": "CA" + uuid.uuid4().hex, "AccountSid": SID, "From": caller}
        sig = RequestValidator(TOKEN).compute_signature(PUBLIC + "/twilio/voice", form)
        voice = await http.post(f"{server.base}/twilio/voice", data=form,
                                headers={"X-Twilio-Signature": sig})  # fmt: skip
    results = await asyncio.gather(*tasks)
    last = max(r.ended for r in results)
    code: int | None = None
    for _ in range(300):
        code = server.proc.poll()
        if code is not None:
            break
        await asyncio.sleep(0.1)
    return DrainResult(
        calls=n, finished=sum(r.error is None and r.lines == len(lines) for r in results),
        health_status=health.status_code,
        new_call_refused="<Hangup" in voice.text and "<Connect" not in voice.text,
        exit_code=code, exit_after_last_call_s=time.monotonic() - last,
    )  # fmt: skip


# -- the command -----------------------------------------------------------------------------


def seeded_patient(dsn: str) -> tuple[str, str, str]:
    """A seeded clinic patient with a booking, unique by name and birth date (so verification
    matches exactly one record): name, date of birth, phone."""
    import psycopg

    with psycopg.connect(dsn) as conn:
        row = conn.execute(
            """select p.first_name || ' ' || p.last_name, p.date_of_birth::text, p.phone_e164
                 from patients p
                where p.customer_id = 'clinic-demo'
                  and exists (select 1 from appointments a where a.patient_id = p.id
                                and a.status = 'booked')
                  and (select count(*) from patients q where q.customer_id = p.customer_id
                         and q.first_name = p.first_name and q.last_name = p.last_name
                         and q.date_of_birth = p.date_of_birth) = 1
                order by p.mrn limit 1"""
        ).fetchone()
    if row is None:
        raise SystemExit("no seeded patient: run make seed")
    return str(row[0]), str(row[1]), str(row[2])


def report(levels: list[Level], delays: Delays, gateway: str) -> str:
    lines = [HEADER, *(lv.row() for lv in levels)]
    lines += [
        "",
        f"Fake providers: end of turn {delays.endpoint_ms:.0f} ms, LLM first token "
        f"{delays.llm_ttft_ms:.0f} +/- {delays.llm_jitter_ms:.0f} ms, TTS first audio "
        f"{delays.tts_ttfb_ms:.0f} ms. Gateway: {gateway}. Server: one process, "
        f"{os.cpu_count()} CPUs on this machine.",
        "TTFA heard by caller: end of the caller's speech to the first audio frame back, so it "
        "includes the fake end-of-turn wait. TTFA pipeline: the production latency observer "
        "(final transcript to first audio).",
    ]
    for lv in levels:
        if lv.failed:
            lines.append(f"{lv.calls} calls: failures {sorted(set(lv.failed))[:5]}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["serve"]:
        parser = argparse.ArgumentParser()
        parser.add_argument("serve")
        parser.add_argument("--port", type=int, required=True)
        parser.add_argument("--host", default="127.0.0.1")  # 0.0.0.0 in the smoke image
        parser.add_argument("--gateway", required=True)
        parser.add_argument("--patient-name")
        parser.add_argument("--patient-dob")
        # The kind smoke test (evals.smoke): the seeded patient, read from DATABASE_URL.
        parser.add_argument("--patient-from-db", action="store_true")
        for name, default in (("endpoint-ms", 300), ("llm-ttft-ms", 350), ("llm-jitter-ms", 100),
                              ("tts-ttfb-ms", 150), ("drain-timeout-s", 300),
                              ("speech-cps", CHARS_PER_SECOND)):  # fmt: skip
            parser.add_argument(f"--{name}", type=float, default=default)
        args = parser.parse_args(argv)
        if args.patient_from_db:
            args.patient_name, args.patient_dob, _ = seeded_patient(os.environ["DATABASE_URL"])
        elif not (args.patient_name and args.patient_dob):
            parser.error("--patient-name and --patient-dob, or --patient-from-db")
        _server_main(args)
        return 0
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--calls", default="1,10,25", help="concurrent calls per level")
    parser.add_argument("--gateway", default=None,
                        help="tool gateway URL (default TOOL_GATEWAY_URL), or 'none'")  # fmt: skip
    parser.add_argument("--ramp-s", type=float, default=3.0, help="calls start spread over this")
    parser.add_argument("--drain", action="store_true", help="then SIGTERM during a level")
    parser.add_argument("--json", type=Path)
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args(argv)
    random.seed(args.seed)
    gateway = args.gateway or os.environ.get("TOOL_GATEWAY_URL", "none")
    if gateway != "none":
        name, dob, phone = seeded_patient(os.environ["DATABASE_URL"])
    else:
        name, dob, phone = "Pat Example", "1980-01-02", "+12025550199"
    patient, delays = (name, dob), Delays()
    lines = caller_lines(patient)
    server = start_server(gateway=gateway, patient=patient, delays=delays)
    levels: list[Level] = []
    drain: DrainResult | None = None
    try:
        for n in (int(x) for x in args.calls.split(",")):
            levels.append(asyncio.run(run_level(server, n, lines, args.ramp_s, phone)))
            print(levels[-1].row(), file=sys.stderr)
        if args.drain:
            drain = asyncio.run(run_drain(server, max(2, int(args.calls.split(",")[-1]) // 2),
                                          lines, phone))  # fmt: skip
    finally:
        if server.proc.poll() is None:
            server.proc.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                server.proc.wait(10)
            if server.proc.poll() is None:
                server.proc.kill()
    print(report(levels, delays, gateway))
    if drain:
        print(f"\nDrain: SIGTERM with {drain.calls} calls in progress: {drain.finished} finished, "
              f"health {drain.health_status}, new call refused: {drain.new_call_refused}, "
              f"exit code {drain.exit_code}, {drain.exit_after_last_call_s:.1f} s after the "
              f"last call ended.")  # fmt: skip
    if args.json:
        args.json.write_text(json.dumps(
            {"levels": [lv.__dict__ for lv in levels], "drain": drain.__dict__ if drain else None},
            indent=2, default=str))  # fmt: skip
    failed = any(lv.ok < lv.calls for lv in levels) or (drain is not None and not drain.ok())
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
