"""The Twilio path end to end against fakes: no Twilio, no providers, no network."""

import asyncio
import base64
import json
import time
import xml.etree.ElementTree as ET
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fakes import FakeProviders
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketTestSession
from starlette.websockets import WebSocketDisconnect
from twilio.http import AsyncHttpClient
from twilio.http.response import Response
from twilio.request_validator import RequestValidator
from twilio.rest import Client
from twilio.rest.api.v2010.account.call import CallInstance

from voice_runtime import failures, session
from voice_runtime.compliance import opening
from voice_runtime.config import load_deployment
from voice_runtime.phone import (
    SettingsError,
    TwilioSettings,
    caller_number,
    finish_call,
    stream_token,
    transfer_for,
    twilio_router,
    valid_stream_token,
    voice_twiml,
)
from voice_runtime.server import create_app
from voice_runtime.session import FallbackClip
from voice_runtime.transcripts import Transcript

CLINIC = load_deployment(Path(__file__).parents[3] / "deployments/clinic-demo/deployment.yaml")
SID, TOKEN, CALL = "AC" + "0" * 32, "test-auth-token", "CA" + "1" * 32
PUBLIC = "https://ring.example.test"
SETTINGS = TwilioSettings(SID, TOKEN, PUBLIC, "+12025550100")
ENV = {
    "TWILIO_ACCOUNT_SID": SID,
    "TWILIO_AUTH_TOKEN": TOKEN,
    "PUBLIC_BASE_URL": PUBLIC,
    "TWILIO_PHONE_NUMBER": "+12025550100",
}


class NoRenderClip(FallbackClip):
    def __init__(self) -> None:
        super().__init__(CLINIC, {})

    def get(self) -> bytes | None:
        return None  # the real one calls Deepgram


@pytest.fixture(autouse=True)
def no_database(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)


@pytest.fixture
def saved(monkeypatch: pytest.MonkeyPatch) -> list[Transcript]:
    transcripts: list[Transcript] = []

    async def save(t: Transcript, _d: object) -> None:
        transcripts.append(t)

    monkeypatch.setattr(session, "_save", save)
    return transcripts


def _client(
    providers: FakeProviders | None = None, twilio: Any = None, settings: Any = SETTINGS
) -> TestClient:
    app = create_app(
        CLINIC,
        {},
        twilio=settings,
        twilio_client=twilio or MagicMock(),
        services=providers or FakeProviders(),
        clip=NoRenderClip(),
    )
    return TestClient(app)


def _signed_post(
    client: TestClient, path: str, form: dict[str, str], *, url: str = "", token: str = TOKEN
) -> Any:
    signature = RequestValidator(token).compute_signature(url or PUBLIC + path, form)
    return client.post(path, data=form, headers={"X-Twilio-Signature": signature})


# Includes an empty value, which Twilio sends and signs.
INCOMING = {"CallSid": CALL, "AccountSid": SID, "From": "+12025550101", "CallerName": ""}


# -- settings --------------------------------------------------------------------------------


def test_settings_come_from_env() -> None:
    s = TwilioSettings.from_env({**ENV, "PUBLIC_BASE_URL": PUBLIC + "/"})
    assert s == SETTINGS
    assert s.stream_url == "wss://ring.example.test/twilio/stream"
    assert TOKEN not in repr(s)


def test_missing_settings_are_all_named() -> None:
    with pytest.raises(SettingsError) as e:
        TwilioSettings.from_env({"TWILIO_AUTH_TOKEN": "  "})
    for name in ENV:
        assert name in str(e.value)


@pytest.mark.parametrize(
    "url", ["http://ring.example.test", "ring.example.test", PUBLIC + "/app", PUBLIC + "?a=1"]
)
def test_public_url_must_be_a_bare_https_origin(url: str) -> None:
    with pytest.raises(SettingsError, match="PUBLIC_BASE_URL"):
        TwilioSettings.from_env({**ENV, "PUBLIC_BASE_URL": url})


# -- webhooks --------------------------------------------------------------------------------


def test_signed_voice_webhook_returns_stream_twiml() -> None:
    with _client() as client:
        response = _signed_post(client, "/twilio/voice", INCOMING)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/xml")
    root = ET.fromstring(response.text)
    assert [child.tag for child in root] == ["Connect"]  # nothing after it: closing = hang up
    stream = root.find("Connect/Stream")
    assert stream is not None
    assert stream.attrib == {"url": "wss://ring.example.test/twilio/stream"}  # no query string
    params = {p.attrib["name"]: p.attrib["value"] for p in stream.findall("Parameter")}
    assert set(params) == {"token", "caller"}
    # The caller's number goes to the stream for the prefetch (D41), bound into the token.
    assert params["caller"] == INCOMING["From"]
    assert valid_stream_token(TOKEN, CALL, params["token"], time.time(), INCOMING["From"])
    assert not valid_stream_token(TOKEN, CALL, params["token"], time.time())
    assert not valid_stream_token(TOKEN, CALL, params["token"], time.time(), "+12025550199")


@pytest.mark.parametrize("raw", ["anonymous", "client:alice", "sip:x@y.test", "", "+1"])
def test_a_caller_without_a_real_number_gets_no_caller_parameter(raw: str) -> None:
    assert caller_number(raw) == ""
    root = ET.fromstring(voice_twiml(SETTINGS, CALL, time.time(), caller_number(raw)))
    names = [p.attrib["name"] for p in root.findall("Connect/Stream/Parameter")]
    assert names == ["token"]


def test_the_stream_hands_on_the_verified_caller_number() -> None:
    got: list[tuple[str, str]] = []

    async def on_stream(_transport: Any, call_sid: str, caller: str) -> None:
        got.append((call_sid, caller))

    app = FastAPI()
    app.include_router(twilio_router(CLINIC, SETTINGS, on_stream))
    caller = "+12025550101"
    twiml = ET.fromstring(voice_twiml(SETTINGS, CALL, time.time(), caller))
    params = {
        p.attrib["name"]: p.attrib["value"] for p in twiml.findall("Connect/Stream/Parameter")
    }
    with TestClient(app) as client, client.websocket_connect("/twilio/stream") as ws:
        ws.send_json(CONNECTED)
        ws.send_json(_start(customParameters=params))
        _wait_for(lambda: got)
    assert got == [(CALL, caller)]


def test_signature_covers_the_query_string() -> None:
    with _client() as client:
        path = "/twilio/voice?tenant=a"
        assert _signed_post(client, path, INCOMING).status_code == 200


@pytest.mark.parametrize(
    "bad",
    [
        {"token": "someone-elses-token"},
        {"url": "http://testserver/twilio/voice"},  # signed for a URL that isn't ours
        {"url": PUBLIC + "/twilio/dial-result"},
    ],
)
def test_wrong_signature_is_rejected(bad: dict[str, str]) -> None:
    with _client() as client:
        assert _signed_post(client, "/twilio/voice", INCOMING, **bad).status_code == 403


def test_missing_or_tampered_signature_is_rejected() -> None:
    with _client() as client:
        assert client.post("/twilio/voice", data=INCOMING).status_code == 403
        signature = RequestValidator(TOKEN).compute_signature(PUBLIC + "/twilio/voice", INCOMING)
        tampered = {**INCOMING, "CallSid": "CA" + "2" * 32}
        headers = {"X-Twilio-Signature": signature}
        assert client.post("/twilio/voice", data=tampered, headers=headers).status_code == 403


def test_forwarded_headers_cannot_change_the_signed_url() -> None:
    form = INCOMING
    signature = RequestValidator(TOKEN).compute_signature("https://evil.test/twilio/voice", form)
    headers = {
        "X-Twilio-Signature": signature,
        "X-Forwarded-Host": "evil.test",
        "Host": "evil.test",
    }
    with _client() as client:
        assert client.post("/twilio/voice", data=form, headers=headers).status_code == 403


# -- unsigned webhooks: the development-only fallback (D73) --------------------------------

DEV = replace(SETTINGS, unsigned_dev_fallback=True)
OUR_NUMBER = SETTINGS.phone_number


def _api_call(**over: Any) -> CallInstance:
    """The SDK's own CallInstance, built from the JSON the REST API returns for a fresh
    inbound call to our number, so the code reads the SDK's real attribute names."""
    created = datetime.now(UTC) - timedelta(seconds=2)
    payload = {
        "sid": CALL,
        "account_sid": SID,
        "direction": "inbound",
        "to": OUR_NUMBER,
        "from": "+12025550177",
        "status": "ringing",
        "date_created": format_datetime(created, usegmt=True),
    }
    payload.update(over)
    if isinstance(payload["date_created"], datetime):
        payload["date_created"] = format_datetime(payload["date_created"], usegmt=True)
    return CallInstance(MagicMock(), payload, SID)


def _dev_client(*calls: Any) -> tuple[TestClient, MagicMock]:
    twilio = MagicMock()
    twilio.calls.return_value.fetch_async = AsyncMock(side_effect=list(calls))
    return _client(twilio=twilio, settings=DEV), twilio


def test_the_fallback_is_off_by_default_and_refused_in_production() -> None:
    assert TwilioSettings.from_env(ENV).unsigned_dev_fallback is False
    for env in ({}, {"RINGLEADER_ENV": "production"}, {"RINGLEADER_ENV": "staging"}):
        with pytest.raises(SettingsError, match="development only"):
            TwilioSettings.from_env({**ENV, **env, "TWILIO_UNSIGNED_DEV_FALLBACK": "1"})
    dev = {**ENV, "RINGLEADER_ENV": "development", "TWILIO_UNSIGNED_DEV_FALLBACK": "1"}
    assert TwilioSettings.from_env(dev).unsigned_dev_fallback is True
    with pytest.raises(SettingsError, match="must be 1"):
        TwilioSettings.from_env({**dev, "TWILIO_UNSIGNED_DEV_FALLBACK": "yes"})


def test_with_the_flag_off_an_unsigned_post_is_403_and_the_api_is_never_asked() -> None:
    twilio = MagicMock()
    with _client(twilio=twilio) as client:
        assert client.post("/twilio/voice", data=INCOMING).status_code == 403
    twilio.calls.assert_not_called()


def test_with_the_flag_on_a_live_call_the_api_confirms_is_answered() -> None:
    client, twilio = _dev_client(_api_call())
    forged_from = {**INCOMING, "From": "+12025550199"}
    with client:
        response = client.post("/twilio/voice", data=forged_from)
    assert response.status_code == 200
    twilio.calls.assert_called_once_with(CALL)
    stream = ET.fromstring(response.text).find("Connect/Stream")
    assert stream is not None
    params = {p.attrib["name"]: p.attrib["value"] for p in stream.findall("Parameter")}
    # The caller comes from the API's record, not from the unsigned form.
    assert params["caller"] == "+12025550177"
    assert valid_stream_token(TOKEN, CALL, params["token"], time.time(), "+12025550177")


def test_an_outbound_api_call_from_our_number_is_accepted_without_a_caller() -> None:
    client, _ = _dev_client(
        _api_call(direction="outbound-api", **{"from": OUR_NUMBER}, to="+12025550177",
                  status="in-progress")
    )  # fmt: skip
    with client:
        response = client.post("/twilio/voice", data=INCOMING)
    assert response.status_code == 200
    stream = ET.fromstring(response.text).find("Connect/Stream")
    assert stream is not None
    assert {p.attrib["name"] for p in stream.findall("Parameter")} == {"token"}


def test_a_reused_call_sid_is_rejected() -> None:
    client, twilio = _dev_client(_api_call(), _api_call())
    with client:
        assert client.post("/twilio/voice", data=INCOMING).status_code == 200
        assert client.post("/twilio/voice", data=INCOMING).status_code == 403
    assert twilio.calls.call_count == 1  # the replay is refused before asking the API


@pytest.mark.parametrize(
    "api",
    [
        LookupError("20404 not found"),  # a made-up CallSid: the API has no such call
        _api_call(account_sid="AC" + "9" * 32),
        _api_call(to="+12025550111"),  # inbound, but not to our number
        _api_call(direction="outbound-api", **{"from": "+12025550111"}),
        _api_call(direction="outbound-dial"),
        _api_call(status="completed"),
        _api_call(date_created=None),
    ],
)
def test_a_forged_call_sid_is_rejected(api: Any) -> None:
    client, _ = _dev_client(api)
    with client:
        assert client.post("/twilio/voice", data=INCOMING).status_code == 403


@pytest.mark.parametrize(
    "form",
    [
        {**INCOMING, "CallSid": "CA123"},
        {**INCOMING, "AccountSid": "AC" + "9" * 32},
        {k: v for k, v in INCOMING.items() if k != "CallSid"},
    ],
)
def test_a_malformed_or_foreign_form_is_rejected_without_asking_the_api(form: Any) -> None:
    client, twilio = _dev_client(_api_call())
    with client:
        assert client.post("/twilio/voice", data=form).status_code == 403
    twilio.calls.assert_not_called()


def test_a_call_older_than_60_seconds_is_rejected() -> None:
    old = datetime.now(UTC) - timedelta(seconds=61)
    client, _ = _dev_client(_api_call(date_created=old))
    with client:
        assert client.post("/twilio/voice", data=INCOMING).status_code == 403


def test_with_the_flag_on_a_signed_request_is_still_checked_by_its_signature() -> None:
    client, twilio = _dev_client(_api_call())
    with client:
        assert _signed_post(client, "/twilio/voice", INCOMING, token="wrong").status_code == 403
        assert _signed_post(client, "/twilio/voice", INCOMING).status_code == 200
    twilio.calls.assert_not_called()


def test_the_fallback_covers_only_the_voice_webhook() -> None:
    client, twilio = _dev_client(_api_call())
    with client:
        assert client.post("/twilio/dial-result", data=INCOMING).status_code == 403
    twilio.calls.assert_not_called()


@pytest.mark.parametrize(
    ("status", "apologizes"),
    [("completed", False), ("no-answer", True), ("busy", True), ("failed", True)],
)
def test_dial_result(status: str, apologizes: bool) -> None:
    form = {"CallSid": CALL, "DialCallStatus": status}
    with _client() as client:
        response = _signed_post(client, "/twilio/dial-result", form)
        assert client.post("/twilio/dial-result", data=form).status_code == 403
    root = ET.fromstring(response.text)
    assert [c.tag for c in root] == (["Say", "Hangup"] if apologizes else ["Hangup"])


def test_healthz_and_metrics() -> None:
    with _client() as client:
        assert client.get("/healthz").json() == {
            "status": "ok", "deployment": "clinic-demo", "active_calls": 0
        }  # fmt: skip
        metrics = client.get("/metrics")
        assert metrics.status_code == 200
        assert "ringleader_calls_total" in metrics.text


def test_browser_routes_are_off_in_phone_mode() -> None:
    with _client() as client:
        assert client.post("/api/offer", json={}).status_code == 404
        assert client.post("/start").status_code == 404


# -- stream token ----------------------------------------------------------------------------


def test_stream_token() -> None:
    token = stream_token(TOKEN, CALL, 1000)
    assert valid_stream_token(TOKEN, CALL, token, now=999)
    assert not valid_stream_token(TOKEN, CALL, token, now=1001)  # expired
    assert not valid_stream_token(TOKEN, "CAother", token, now=999)
    assert not valid_stream_token("other", CALL, token, now=999)
    extended = "9999." + token.split(".")[1]
    assert not valid_stream_token(TOKEN, CALL, extended, now=999)
    for junk in ("", "abc", ".", "1000.", "-1.x", "²000.x", "1000.é"):
        assert not valid_stream_token(TOKEN, CALL, junk, now=999)


# -- media stream ----------------------------------------------------------------------------


def _token_from_twiml(call_sid: str = CALL) -> str:
    parameter = ET.fromstring(voice_twiml(SETTINGS, call_sid, time.time())).find(
        "Connect/Stream/Parameter"
    )
    assert parameter is not None
    return parameter.attrib["value"]


def _bound_token(caller: str) -> str:
    return stream_token(TOKEN, CALL, int(time.time()) + 60, caller)


def _start(**overrides: Any) -> dict[str, Any]:
    start = {
        "accountSid": SID,
        "streamSid": "MZ123",
        "callSid": CALL,
        "tracks": ["inbound"],
        "mediaFormat": {"encoding": "audio/x-mulaw", "sampleRate": 8000, "channels": 1},
        "customParameters": {"token": _token_from_twiml()},
    }
    return {"event": "start", "streamSid": "MZ123", "start": {**start, **overrides}}


CONNECTED = {"event": "connected", "protocol": "Call", "version": "1.0.0"}


def _media(n: int) -> dict[str, Any]:
    payload = base64.b64encode(b"\x12" * 160).decode()  # 20 ms of mu-law
    media = {"track": "inbound", "chunk": str(n), "timestamp": str(n * 20), "payload": payload}
    return {"event": "media", "streamSid": "MZ123", "media": media}


def _receive_media(ws: WebSocketTestSession) -> bytes:
    message = json.loads(ws.receive_text())
    assert (message["event"], message["streamSid"]) == ("media", "MZ123")
    return base64.b64decode(message["media"]["payload"])


def _wait_for(condition: Any) -> None:
    deadline = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def test_stream_carries_audio_both_ways(saved: list[Transcript]) -> None:
    providers = FakeProviders()
    twilio = MagicMock()
    with _client(providers, twilio) as client:
        with client.websocket_connect("/twilio/stream") as ws:
            ws.send_json(CONNECTED)
            ws.send_json(_start())
            greeting = _receive_media(ws)  # our TTS audio, as 8 kHz mu-law
            assert len(set(greeting)) >= 1 and greeting != b"\xff" * len(greeting)
            stt, tts = providers.calls[0]
            assert tts.said == [opening(CLINIC)]
            assert tts.sample_rate == 8000
            for n in range(1, 26):
                ws.send_json(_media(n))
            ws.send_text("not json")  # ignored, the call goes on
            ws.send_json({"event": "mark", "streamSid": "MZ123", "mark": {"name": "x"}})
            _wait_for(lambda: sum(len(f.audio) for f in stt.audio) >= 4000)
            assert {f.sample_rate for f in stt.audio} == {8000}
            ws.send_json({"event": "stop", "streamSid": "MZ123", "stop": {"callSid": CALL}})
            ws.close()
        _wait_for(lambda: saved)
    assert saved[0].channel == "phone"
    twilio.calls.assert_not_called()  # a normal hang-up makes no REST request


@pytest.mark.parametrize(
    "message",
    [
        _start(customParameters={}),
        _start(customParameters={"token": "1.bad"}),
        _start(customParameters={"token": _token_from_twiml("CAother")}),
        # A caller number the token wasn't made for (D41): another number, or one added.
        _start(customParameters={"token": _bound_token("+12025550101"), "caller": "+12025550199"}),
        _start(customParameters={"token": _token_from_twiml(), "caller": "+12025550101"}),
        _start(accountSid="ACsomeoneelse"),
        _start(streamSid=None),
        _start(callSid=None),
        {"event": "start", "start": "nonsense"},
        {"event": "start"},
        {"event": "media"},
    ],
)
def test_unauthorized_stream_is_closed_before_anything_is_built(message: dict[str, Any]) -> None:
    providers = FakeProviders()
    with _client(providers) as client, client.websocket_connect("/twilio/stream") as ws:
        for m in (CONNECTED, message, _media(1), _media(2)):
            ws.send_json(m)
            if m is message and message.get("event") == "start":
                break
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_text()
    assert closed.value.code == 1008
    assert providers.calls == []


@pytest.mark.parametrize("first", ["not json", "[1]"])
def test_garbage_stream_is_closed(first: str) -> None:
    with _client() as client, client.websocket_connect("/twilio/stream") as ws:
        ws.send_text(first)
        with pytest.raises(WebSocketDisconnect):
            ws.receive_text()


# -- transfer --------------------------------------------------------------------------------


def _assert_transfer_twiml(twiml: str) -> None:
    root = ET.fromstring(twiml)
    assert [c.tag for c in root] == ["Say", "Dial"]
    say, dial = root
    assert say.text == f"{failures.APOLOGY} {CLINIC.escalation.handoff_message}"
    assert say.attrib == {"language": "en-US"}
    assert dial.attrib["action"] == PUBLIC + "/twilio/dial-result"
    assert [(n.tag, n.text) for n in dial] == [("Number", CLINIC.escalation.handoff_number)]


class RecordingHttp(AsyncHttpClient):
    """The network edge of the real Twilio client."""

    def __init__(self, status: int = 200) -> None:
        super().__init__(MagicMock(), True)
        self.status = status
        self.requests: list[tuple[str, str, dict[str, Any]]] = []

    async def request(self, method: str, url: str, *args: Any, **kwargs: Any) -> Response:
        self.requests.append((method, url, kwargs["data"]))
        return Response(self.status, json.dumps({"sid": CALL, "message": "x", "code": 20001}))


def test_transfer_updates_the_live_call_through_the_twilio_api() -> None:
    http = RecordingHttp()
    transfer = transfer_for(Client(SID, TOKEN, http_client=http), SETTINGS, CLINIC, CALL)
    asyncio.run(transfer(failures.handoff_line(CLINIC)))
    [(method, url, data)] = http.requests
    assert method == "POST"
    assert url == f"https://api.twilio.com/2010-04-01/Accounts/{SID}/Calls/{CALL}.json"
    assert list(data) == ["Twiml"]
    _assert_transfer_twiml(data["Twiml"])


def test_transfer_raises_when_twilio_refuses() -> None:
    client = Client(SID, TOKEN, http_client=RecordingHttp(status=400))
    transfer = transfer_for(client, SETTINGS, CLINIC, CALL)
    with pytest.raises(Exception, match="400"):
        asyncio.run(transfer("line"))


def test_provider_failure_on_a_phone_call_transfers_it(
    monkeypatch: pytest.MonkeyPatch, saved: list[Transcript]
) -> None:
    monkeypatch.setattr(failures, "TRANSFER_DRAIN_S", 0.05)
    twilio = MagicMock()
    update = twilio.calls.return_value.update_async = AsyncMock()
    with _client(FakeProviders(stt_fails=True), twilio) as client:
        with client.websocket_connect("/twilio/stream") as ws:
            ws.send_json(CONNECTED)
            ws.send_json(_start())
            ws.send_json(_media(1))
            for n in range(2, 12):
                ws.send_json(_media(n))
            _wait_for(lambda: update.await_count)
            ws.close()
        _wait_for(lambda: saved)
    twilio.calls.assert_called_once_with(CALL)
    update.assert_awaited_once()
    _assert_transfer_twiml(update.await_args.kwargs["twiml"])
    # The opening (D45) is recorded when it starts playing, which here is after the handoff.
    said = [t.text for t in saved[0].turns if not t.metadata.get("opening")]
    assert said[-1] == failures.handoff_line(CLINIC)


# -- the end of a call (flake seen in CI: test_provider_failure_on_a_phone_call_transfers_it) --


def test_a_cancellation_leaking_out_of_a_finished_call_is_absorbed() -> None:
    async def call_whose_teardown_leaks() -> None:
        inner = asyncio.create_task(asyncio.sleep(10))
        await asyncio.sleep(0)
        inner.cancel()
        await inner  # raises CancelledError here, though nobody cancelled this task

    async def main() -> str:
        await finish_call(call_whose_teardown_leaks())
        return "returned normally"

    assert asyncio.run(main()) == "returned normally"


def test_a_real_cancellation_of_the_call_still_propagates() -> None:
    async def main() -> None:
        task = asyncio.create_task(finish_call(asyncio.sleep(10)))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
