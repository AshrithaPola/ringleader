"""Graceful shutdown (D44): drain calls on the first signal, refuse new ones, end the rest at
the limit. Against fakes: no Twilio, no providers."""

import asyncio
import signal
import socket
import time
from typing import Any

import httpx
import pytest
import uvicorn
from fakes import FakeProviders
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_phone import (
    CLINIC,
    CONNECTED,
    INCOMING,
    NoRenderClip,
    _client,
    _media,
    _receive_media,
    _signed_post,
    _start,
    _wait_for,
)

from voice_runtime.drain import DRAIN_LINE, CallTracker, DrainingServer
from voice_runtime.observability import DRAINING
from voice_runtime.server import create_app

# -- the tracker -----------------------------------------------------------------------------


def test_draining_waits_for_calls_that_finish_in_time() -> None:
    async def scenario() -> tuple[int, float]:
        tracker = CallTracker()
        stopped: list[str] = []

        async def call(seconds: float) -> None:
            async with tracker.track(f"c{seconds}", lambda line: _note(stopped, line)):
                await asyncio.sleep(seconds)

        tasks = [asyncio.create_task(call(s)) for s in (0.1, 0.3)]
        await asyncio.sleep(0.01)
        assert tracker.active == 2
        started = time.monotonic()
        ended = await tracker.drain(timeout_s=5)
        await asyncio.gather(*tasks)
        assert not tracker.accepting and tracker.active == 0 and stopped == []
        return ended, time.monotonic() - started

    ended, took = asyncio.run(scenario())
    assert ended == 0 and 0.25 < took < 1.0  # waited for the longer call, no more


def test_calls_still_going_at_the_limit_hear_why_and_end() -> None:
    async def scenario() -> tuple[int, list[str], int]:
        tracker = CallTracker()
        stopped: list[str] = []
        finish = asyncio.Event()

        async def stop(line: str) -> None:
            stopped.append(line)
            finish.set()  # like EndFrame: the call ends once the line is said

        async def long_call() -> None:
            async with tracker.track("long", stop):
                await finish.wait()

        task = asyncio.create_task(long_call())
        await asyncio.sleep(0.01)
        ended = await tracker.drain(timeout_s=0.1)
        await task
        return ended, stopped, tracker.active

    ended, stopped, active = asyncio.run(scenario())
    assert (ended, stopped, active) == (1, [DRAIN_LINE], 0)


def test_draining_sets_the_gauge() -> None:
    tracker = CallTracker()
    DRAINING.set(0)
    tracker.start_draining()
    assert DRAINING._value.get() == 1
    DRAINING.set(0)


async def _note(stopped: list[str], line: str) -> None:
    stopped.append(line)


# -- the server while draining ---------------------------------------------------------------


def test_health_turns_503_and_new_phone_calls_hear_the_call_back_line() -> None:
    with _client() as client:
        assert client.get("/healthz").json()["status"] == "ok"
        app: FastAPI = client.app  # type: ignore[assignment]
        app.state.calls.start_draining()
        health = client.get("/healthz")
        assert health.status_code == 503
        assert client.get("/livez").status_code == 200  # liveness: never restart a drain
        assert health.json() == {"status": "draining", "deployment": "clinic-demo",
                                 "active_calls": 0}  # fmt: skip
        twiml = _signed_post(client, "/twilio/voice", INCOMING).text
        assert "<Hangup" in twiml and "call back" in twiml and "<Connect" not in twiml
        # Unsigned requests still get nothing, draining or not.
        assert client.post("/twilio/voice", data=INCOMING).status_code == 403
    DRAINING.set(0)


def test_a_call_in_progress_is_tracked_and_ended_with_the_apology_at_the_limit() -> None:
    providers = FakeProviders()
    with _client(providers) as client:
        app: FastAPI = client.app  # type: ignore[assignment]
        calls: CallTracker = app.state.calls
        with client.websocket_connect("/twilio/stream") as ws:
            ws.send_json(CONNECTED)
            ws.send_json(_start())
            _receive_media(ws)  # the greeting
            _wait_for(lambda: calls.active == 1)
            ws.send_json(_media(1))

            async def drain() -> int:
                return await calls.drain(timeout_s=0.2, end_grace_s=5)

            ended = client.portal.call(drain)  # type: ignore[union-attr]
            assert ended == 1
            _, tts = providers.calls[0]
            assert tts.said[-1] == DRAIN_LINE
            assert calls.active == 0
    DRAINING.set(0)


def test_browser_sessions_are_refused_while_draining() -> None:
    app = create_app(CLINIC, {}, browser=True, services=FakeProviders(), clip=NoRenderClip())
    with TestClient(app) as client:
        client.app.state.calls.start_draining()  # type: ignore[attr-defined]
        assert client.post("/api/offer", json={}).status_code == 503
        assert client.post("/start").status_code == 503
    DRAINING.set(0)


# -- the real server: a signal drains, a second one doesn't wait -----------------------------


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


async def _serve(
    tracker: CallTracker, drain_s: float
) -> tuple[DrainingServer, asyncio.Task[Any], int]:
    app = FastAPI()

    @app.get("/healthz")
    async def health() -> dict[str, bool]:
        return {"accepting": tracker.accepting}

    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="off")
    server = DrainingServer(config, tracker, drain_s)
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]  # pytest's thread
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    return server, task, port


def test_sigterm_waits_for_the_call_then_shuts_down() -> None:
    async def scenario() -> None:
        tracker = CallTracker()
        server, task, port = await _serve(tracker, drain_s=5)
        done = asyncio.Event()

        async def call() -> None:
            async with tracker.track("c1", lambda _line: _set(done)):
                await done.wait()

        call_task = asyncio.create_task(call())
        await asyncio.sleep(0.01)
        server.handle_exit(signal.SIGTERM, None)
        await asyncio.sleep(0.2)
        assert not server.should_exit and not task.done()  # still serving the call
        async with httpx.AsyncClient() as http:  # and still answering (a load balancer asks)
            assert (await http.get(f"http://127.0.0.1:{port}/healthz")).json() == {
                "accepting": False
            }
        done.set()  # the caller hangs up
        await asyncio.wait_for(task, 5)
        await call_task
        assert server.should_exit

    asyncio.run(scenario())
    DRAINING.set(0)


def test_a_second_signal_does_not_wait() -> None:
    async def scenario() -> None:
        tracker = CallTracker()
        server, task, _ = await _serve(tracker, drain_s=60)
        never = asyncio.Event()

        async def call() -> None:
            async with tracker.track("c1", lambda _line: _noop()):
                await never.wait()

        call_task = asyncio.create_task(call())
        await asyncio.sleep(0.01)
        server.handle_exit(signal.SIGTERM, None)
        await asyncio.sleep(0.05)
        assert not server.should_exit
        server.handle_exit(signal.SIGTERM, None)
        await asyncio.wait_for(task, 5)
        call_task.cancel()

    asyncio.run(scenario())
    DRAINING.set(0)


async def _set(event: asyncio.Event) -> None:
    event.set()


async def _noop() -> None:
    return None


@pytest.fixture(autouse=True)
def _reset_gauge() -> Any:
    yield
    DRAINING.set(0)
