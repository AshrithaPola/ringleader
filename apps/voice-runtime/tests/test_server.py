import asyncio
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import numpy as np
import pytest
import uvicorn
from aiortc import RTCPeerConnection, RTCSessionDescription
from aiortc.mediastreams import AudioStreamTrack
from fakes import FakeProviders
from fastapi.testclient import TestClient

from voice_runtime.compliance import opening
from voice_runtime.config import load_deployment
from voice_runtime.server import create_app
from voice_runtime.session import FallbackClip

ROOT = Path(__file__).parents[3]
CLINIC = load_deployment(ROOT / "deployments/clinic-demo/deployment.yaml")
KEYS = {"DEEPGRAM_API_KEY": "dg-test", "GROQ_API_KEY": "gsk-test"}  # all a Groq setup needs (D53)
GATEWAY = {"TOOL_GATEWAY_URL": "http://gateway.test", "TOOL_GATEWAY_TOKEN": "t" * 32}


def _run_server(cwd: Path, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    clinic = str(ROOT / "deployments/clinic-demo/deployment.yaml")
    clean = {"PATH": os.environ["PATH"], "DEPLOYMENT": clinic, **env}
    return subprocess.run(
        [sys.executable, "-m", "voice_runtime.server", *args],
        cwd=cwd,
        env=clean,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_startup_names_missing_provider_keys(tmp_path: Path) -> None:
    result = _run_server(tmp_path, {}, "--browser")
    assert result.returncode == 1
    # Groq for both the primary and the fallback LLM: one key (D53). No Anthropic key.
    missing = "DEEPGRAM_API_KEY, GROQ_API_KEY, TOOL_GATEWAY_URL, TOOL_GATEWAY_TOKEN"
    assert f"missing settings: {missing}" in result.stderr
    assert "Traceback" not in result.stderr


def test_startup_names_missing_twilio_settings(tmp_path: Path) -> None:
    result = _run_server(tmp_path, KEYS)
    assert result.returncode == 1
    expected = (
        "TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, PUBLIC_BASE_URL, TWILIO_PHONE_NUMBER, "
        "TOOL_GATEWAY_URL"
    )
    assert expected in result.stderr
    assert "Traceback" not in result.stderr


def test_real_environment_wins_over_dotenv(tmp_path: Path) -> None:
    # .env supplies the keys we lack, but must not override PUBLIC_BASE_URL, which is set.
    dotenv = {**KEYS, **GATEWAY, "TWILIO_ACCOUNT_SID": "AC1", "TWILIO_AUTH_TOKEN": "t"}
    dotenv["TWILIO_PHONE_NUMBER"] = "+12025550100"
    dotenv["PUBLIC_BASE_URL"] = "https://from-dotenv.example.test"
    (tmp_path / ".env").write_text("".join(f"{k}={v}\n" for k, v in dotenv.items()))
    result = _run_server(tmp_path, {"PUBLIC_BASE_URL": "http://from-real-env"})
    assert "PUBLIC_BASE_URL must be https" in result.stderr


def test_server_never_imports_the_dotenv_overriding_runner() -> None:
    code = "import sys, voice_runtime.server; print('pipecat.runner.run' in sys.modules)"
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=60
    )
    assert out.stdout.splitlines()[-1] == "False"  # a library prints on import


class NoRenderClip(FallbackClip):
    def __init__(self) -> None:
        super().__init__(CLINIC, {})

    def get(self) -> bytes | None:
        return None


def test_browser_mode_serves_the_client_and_no_twilio_routes() -> None:
    app = create_app(CLINIC, KEYS, browser=True, services=FakeProviders(), clip=NoRenderClip())
    with TestClient(app) as client:
        assert client.get("/client/").status_code == 200
        assert client.post("/start").json()["sessionId"]
        assert client.get("/healthz").status_code == 200
        assert client.post("/twilio/voice").status_code == 404


def test_browser_call_over_loopback_webrtc(monkeypatch: pytest.MonkeyPatch) -> None:
    """A real WebRTC peer against a real server: the greeting arrives as audio."""
    monkeypatch.delenv("DATABASE_URL", raising=False)
    providers = FakeProviders()
    app = create_app(CLINIC, KEYS, browser=True, services=providers, clip=NoRenderClip())
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline
        time.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]

    async def call() -> None:
        import aiohttp

        pc = RTCPeerConnection()
        pc.addTrack(AudioStreamTrack())
        pc.addTransceiver("video", direction="recvonly")
        heard = asyncio.Event()
        tasks: list[asyncio.Task[None]] = []

        async def listen(track: AudioStreamTrack) -> None:
            while True:
                frame = await track.recv()
                if np.abs(frame.to_ndarray()).max() > 1000:
                    heard.set()
                    return

        @pc.on("track")
        def on_track(track: AudioStreamTrack) -> None:
            if track.kind == "audio":
                tasks.append(asyncio.create_task(listen(track)))

        await pc.setLocalDescription(await pc.createOffer())
        offer = {"sdp": pc.localDescription.sdp, "type": pc.localDescription.type}
        url = f"http://127.0.0.1:{port}/api/offer"
        async with aiohttp.ClientSession() as http, http.post(url, json=offer) as response:
            response.raise_for_status()
            answer = await response.json()
        await pc.setRemoteDescription(RTCSessionDescription(answer["sdp"], answer["type"]))
        try:
            await asyncio.wait_for(heard.wait(), 20)
        finally:
            await pc.close()
            for task in tasks:
                task.cancel()

    try:
        asyncio.run(call())
    finally:
        server.should_exit = True
        thread.join(timeout=10)
    assert providers.calls[0][1].said == [opening(CLINIC)]


def test_llm_keys_follow_the_configured_providers() -> None:
    from fakes import on_anthropic

    from voice_runtime.server import llm_keys

    assert llm_keys(CLINIC) == ["GROQ_API_KEY"]  # primary and fallback share it
    assert llm_keys(on_anthropic(CLINIC)) == ["ANTHROPIC_API_KEY"]
    fb = CLINIC.providers.llm.model_copy(
        update={"provider": "anthropic", "model": "claude-haiku-5-5"}
    )
    mixed = CLINIC.model_copy(
        update={"providers": CLINIC.providers.model_copy(update={"llm_fallback": fb})}
    )
    assert llm_keys(mixed) == ["GROQ_API_KEY", "ANTHROPIC_API_KEY"]
