"""Warm transfer through a Twilio conference, with the Twilio client mocked."""

import asyncio
import xml.etree.ElementTree as ET
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fakes import FakeProviders
from fastapi.testclient import TestClient
from test_phone import CLINIC, PUBLIC, SETTINGS, NoRenderClip, _signed_post

from voice_runtime import warm as warm_module
from voice_runtime.server import create_app
from voice_runtime.warm import FALLBACK_LINE, HOLD_LINE, WarmTransfers, room_name

CALLER = "CA" + "7" * 32
ROOM = room_name(CALLER)
BRIEFING = (
    "Hi, this is Ava, the virtual assistant. I have a caller who asked to speak with someone."
)


def twilio(*, update_fails: bool = False, create_fails: bool = False) -> MagicMock:
    client = MagicMock()
    update = AsyncMock(side_effect=RuntimeError("twilio 500") if update_fails else None)
    client.calls.return_value.update_async = update
    client.calls.create_async = AsyncMock(
        side_effect=RuntimeError("twilio 500") if create_fails else None
    )
    return client


def caller_twiml(client: MagicMock, n: int = 0) -> ET.Element:
    call = client.calls.return_value.update_async.await_args_list[n]
    return ET.fromstring(call.kwargs["twiml"])


def start(client: MagicMock) -> WarmTransfers:
    warm = WarmTransfers(client, SETTINGS, CLINIC)
    asyncio.run(warm.for_call(CALLER)(BRIEFING))
    return warm


def test_caller_goes_on_hold_in_a_conference_named_after_the_call() -> None:
    client = twilio()
    start(client)
    client.calls.assert_any_call(CALLER)
    root = caller_twiml(client)
    assert [c.tag for c in root] == ["Say", "Dial"]
    assert root[0].text == HOLD_LINE
    conf = root.find("Dial/Conference")
    assert conf is not None and conf.text == ROOM
    # The caller waits (hold music) until staff join, and their hang-up ends the conference.
    assert conf.attrib["startConferenceOnEnter"] == "false"
    assert conf.attrib["endConferenceOnExit"] == "true"


def test_front_desk_is_called_and_briefed_with_a_keypress_to_accept() -> None:
    client = twilio()
    start(client)
    kwargs = client.calls.create_async.await_args.kwargs
    assert kwargs["to"] == CLINIC.escalation.handoff_number
    assert kwargs["from_"] == SETTINGS.phone_number
    assert kwargs["timeout"] == warm_module.STAFF_RING_S
    assert kwargs["status_callback"] == f"{PUBLIC}/twilio/warm/status?room={ROOM}"
    assert kwargs["status_callback_event"] == ["completed"]
    root = ET.fromstring(kwargs["twiml"])
    gather = root.find("Gather")
    assert gather is not None
    assert gather.attrib["action"] == f"{PUBLIC}/twilio/warm/accept?room={ROOM}"
    assert gather.attrib["numDigits"] == "1"
    say = gather.find("Say")
    assert say is not None and say.text == f"{BRIEFING} Press 1 to take the call."
    assert [c.tag for c in root][-1] == "Hangup"  # no key press: hang up, which falls back


def test_if_the_front_desk_cannot_be_called_the_caller_gets_the_cold_transfer() -> None:
    client = twilio(create_fails=True)
    warm = start(client)
    fallback = caller_twiml(client, 1)
    assert [c.tag for c in fallback] == ["Say", "Dial"]
    assert fallback[0].text == FALLBACK_LINE
    assert [(n.tag, n.text) for n in fallback[1]] == [("Number", CLINIC.escalation.handoff_number)]
    assert warm.rooms == {}


def test_if_the_caller_cannot_be_moved_nobody_is_called_and_the_flow_hears_it() -> None:
    client = twilio(update_fails=True)
    warm = WarmTransfers(client, SETTINGS, CLINIC)
    with pytest.raises(RuntimeError):
        asyncio.run(warm.for_call(CALLER)(BRIEFING))
    client.calls.create_async.assert_not_awaited()
    assert warm.rooms == {}


def test_the_transfer_survives_the_pipeline_being_cancelled() -> None:
    # Moving the caller closes our media stream, which cancels the code that asked for it.
    client = twilio()

    async def slow_update(**_: Any) -> None:
        await asyncio.sleep(0.05)

    client.calls.return_value.update_async = AsyncMock(side_effect=slow_update)
    warm = WarmTransfers(client, SETTINGS, CLINIC)

    async def go() -> None:
        task = asyncio.create_task(warm.for_call(CALLER)(BRIEFING))
        await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.sleep(0.2)

    asyncio.run(go())
    client.calls.create_async.assert_awaited_once()


# -- webhooks ----------------------------------------------------------------------------------


@pytest.fixture
def app() -> tuple[TestClient, MagicMock]:
    client = twilio()
    test_client = TestClient(
        create_app(
            CLINIC, {}, twilio=SETTINGS, twilio_client=client, services=FakeProviders(),
            clip=NoRenderClip(),
        )
    )  # fmt: skip
    return test_client, client


def _warm(test_client: TestClient) -> WarmTransfers:
    warm = test_client.app.state.warm_transfers  # type: ignore[attr-defined]
    assert isinstance(warm, WarmTransfers)
    return warm


def _begin(test_client: TestClient) -> WarmTransfers:
    warm = _warm(test_client)
    test_client.portal.call(warm.start, CALLER, BRIEFING)  # type: ignore[union-attr]
    return warm


def test_pressing_1_joins_the_staff_member_to_the_callers_conference(
    app: tuple[TestClient, MagicMock],
) -> None:
    test_client, _ = app
    with test_client:
        _begin(test_client)
        path = f"/twilio/warm/accept?room={ROOM}"
        res = _signed_post(test_client, path, {"CallSid": "CA1", "Digits": "1"})
        root = ET.fromstring(res.text)
        conf = root.find("Dial/Conference")
        assert conf is not None and conf.text == ROOM
        assert conf.attrib["startConferenceOnEnter"] == "true"  # ends the caller's hold
        again = _signed_post(test_client, path, {"CallSid": "CA1", "Digits": "1"})
        assert ET.fromstring(again.text).find("Dial") is None  # only once


def test_accept_and_status_need_twilios_signature(app: tuple[TestClient, MagicMock]) -> None:
    test_client, client = app
    with test_client:
        _begin(test_client)
        assert (
            test_client.post(f"/twilio/warm/accept?room={ROOM}", data={"Digits": "1"}).status_code
            == 403
        )
        status = test_client.post(
            f"/twilio/warm/status?room={ROOM}", data={"CallStatus": "no-answer"}
        )
        assert status.status_code == 403
        assert client.calls.return_value.update_async.await_count == 1  # only the hold


@pytest.mark.parametrize("status", ["no-answer", "busy", "failed", "completed"])
def test_no_answer_or_no_keypress_falls_back_to_cold_transfer_once(
    app: tuple[TestClient, MagicMock], status: str
) -> None:
    test_client, client = app
    with test_client:
        _begin(test_client)
        path = f"/twilio/warm/status?room={ROOM}"
        assert (
            _signed_post(test_client, path, {"CallSid": "CA1", "CallStatus": status}).status_code
            == 204
        )
        _signed_post(test_client, path, {"CallSid": "CA1", "CallStatus": status})
    updates = client.calls.return_value.update_async.await_args_list
    assert len(updates) == 2  # hold, then one fallback
    assert ET.fromstring(updates[1].kwargs["twiml"])[0].text == FALLBACK_LINE


def test_a_staff_member_who_declines_triggers_the_fallback(
    app: tuple[TestClient, MagicMock],
) -> None:
    test_client, client = app
    with test_client:
        _begin(test_client)
        res = _signed_post(
            test_client, f"/twilio/warm/accept?room={ROOM}", {"CallSid": "CA1", "Digits": "9"}
        )
        assert ET.fromstring(res.text).find("Hangup") is not None
        _signed_post(
            test_client,
            f"/twilio/warm/status?room={ROOM}",
            {"CallSid": "CA1", "CallStatus": "completed"},
        )
    assert client.calls.return_value.update_async.await_count == 2


def test_after_a_connected_call_ends_nothing_else_happens(
    app: tuple[TestClient, MagicMock],
) -> None:
    test_client, client = app
    with test_client:
        warm = _begin(test_client)
        _signed_post(
            test_client, f"/twilio/warm/accept?room={ROOM}", {"CallSid": "CA1", "Digits": "1"}
        )
        _signed_post(
            test_client,
            f"/twilio/warm/status?room={ROOM}",
            {"CallSid": "CA1", "CallStatus": "completed"},
        )
        assert warm.rooms == {}
    assert client.calls.return_value.update_async.await_count == 1


def test_unknown_rooms_are_ignored(app: tuple[TestClient, MagicMock]) -> None:
    test_client, client = app
    with test_client:
        res = _signed_post(test_client, "/twilio/warm/accept?room=rl-CAnope", {"Digits": "1"})
        assert ET.fromstring(res.text).find("Dial") is None
        _signed_post(test_client, "/twilio/warm/status?room=rl-CAnope", {"CallStatus": "no-answer"})
    client.calls.return_value.update_async.assert_not_awaited()
