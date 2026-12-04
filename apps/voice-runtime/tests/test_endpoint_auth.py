"""Every endpoint the phone server exposes, and what protects it (docs/SECURITY.md).

A new route fails the inventory test until someone decides how it is protected and adds it
here and to SECURITY.md's endpoint table."""

from typing import Any
from unittest.mock import MagicMock

import pytest
from fakes import FakeProviders
from fastapi.routing import APIRoute, APIWebSocketRoute
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from test_phone import CLINIC, SETTINGS, NoRenderClip

from voice_runtime.server import create_app

TWILIO_SIGNED = {
    ("POST", "/twilio/voice"),
    ("POST", "/twilio/dial-result"),
    ("POST", "/twilio/warm/accept"),
    ("POST", "/twilio/warm/status"),
    ("POST", "/twilio/warm/conference"),
}
STREAM_TOKEN = {("WS", "/twilio/stream")}  # HMAC token minted in the signed /twilio/voice reply
# No secrets, no call data; kept off the internet by the chart's Ingress (/twilio only).
OPEN = {("GET", "/healthz"), ("GET", "/livez"), ("GET", "/metrics")}


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    app = create_app(CLINIC, {}, twilio=SETTINGS, twilio_client=MagicMock(),
                     services=FakeProviders(), clip=NoRenderClip())  # fmt: skip
    return TestClient(app)


def _routes(client: TestClient) -> set[tuple[str, str]]:
    return _walk(client.app.routes)  # type: ignore[attr-defined]


def _walk(routes: list[Any]) -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for route in routes:
        if hasattr(route, "original_router"):  # an included router (FastAPI keeps it nested)
            assert not getattr(route.include_context, "prefix", ""), "prefix not handled"
            found |= _walk(route.original_router.routes)
        elif isinstance(route, APIRoute):
            found |= {(m, route.path) for m in route.methods if m != "HEAD"}
        elif isinstance(route, APIWebSocketRoute):
            found.add(("WS", route.path))
    return found


def test_every_route_is_in_the_reviewed_inventory(client: TestClient) -> None:
    assert _routes(client) == TWILIO_SIGNED | STREAM_TOKEN | OPEN


@pytest.mark.parametrize("path", sorted(p for _, p in TWILIO_SIGNED))
def test_twilio_routes_refuse_an_unsigned_request(client: TestClient, path: str) -> None:
    form = {"CallSid": "CA" + "1" * 32, "AccountSid": SETTINGS.account_sid}
    assert client.post(path, data=form).status_code == 403
    bad = {"X-Twilio-Signature": "bm90IGEgc2lnbmF0dXJl"}
    assert client.post(path, data=form, headers=bad).status_code == 403


def test_the_media_stream_closes_without_a_valid_token(client: TestClient) -> None:
    start = {"event": "start", "start": {"callSid": "CA" + "1" * 32, "streamSid": "MZ1",
             "accountSid": SETTINGS.account_sid, "customParameters": {"token": "forged"}}}  # fmt: skip
    with client.websocket_connect("/twilio/stream") as ws:
        ws.send_json({"event": "connected"})
        ws.send_json(start)
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
    assert closed.value.code == 1008
