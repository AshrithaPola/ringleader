"""Warm transfer through a Twilio conference, with the Twilio client faked (D24, D25)."""

import asyncio
import os
import uuid
import xml.etree.ElementTree as ET
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import psycopg
import pytest
from fakes import FakeProviders
from fastapi.testclient import TestClient
from test_phone import CLINIC, PUBLIC, SETTINGS, NoRenderClip, _signed_post

from voice_runtime import warm as warm_module
from voice_runtime.server import create_app
from voice_runtime.warm import (
    DISCONNECTED,
    FALLBACK_LINE,
    HOLD_LINE,
    MemoryWarmStore,
    PostgresWarmStore,
    WarmStore,
    WarmTransfers,
    room_name,
)

CALLER = "CA" + "7" * 32
STAFF = "CA" + "5" * 32
ROOM = room_name(CALLER)
BRIEFING = (
    "Hi, this is Ava, the virtual assistant. I have a caller who asked to speak with someone."
)


class FakeCalls:
    """client.calls(sid).update_async(...) per call SID, and client.calls.create_async(...)."""

    def __init__(self, *, update_fails: bool = False, create_fails: bool = False) -> None:
        self.by_sid: dict[str, SimpleNamespace] = {}
        self.update_fails = update_fails
        self.create_async = AsyncMock(
            side_effect=RuntimeError("twilio 500") if create_fails else None,
            return_value=SimpleNamespace(sid=STAFF),
        )

    def __call__(self, sid: str) -> SimpleNamespace:
        if sid not in self.by_sid:
            side_effect = RuntimeError("twilio 500") if self.update_fails else None
            self.by_sid[sid] = SimpleNamespace(update_async=AsyncMock(side_effect=side_effect))
        return self.by_sid[sid]

    def updates(self, sid: str) -> list[dict[str, Any]]:
        call = self.by_sid.get(sid)
        return [c.kwargs for c in call.update_async.await_args_list] if call else []


def twilio(**kwargs: bool) -> SimpleNamespace:
    return SimpleNamespace(calls=FakeCalls(**kwargs))


def twiml(update: dict[str, Any]) -> ET.Element:
    return ET.fromstring(update["twiml"])


def started(client: SimpleNamespace, store: WarmStore | None = None) -> WarmTransfers:
    warm = WarmTransfers(client, SETTINGS, CLINIC, store)
    asyncio.run(warm.for_call(CALLER, str(uuid.uuid4()))(BRIEFING))
    return warm


def run(coro: Any) -> Any:
    return asyncio.run(coro)


# -- start ------------------------------------------------------------------------------------


def test_caller_goes_on_hold_in_a_conference_named_after_the_call() -> None:
    client = twilio()
    started(client)
    [hold] = client.calls.updates(CALLER)
    root = twiml(hold)
    assert [c.tag for c in root] == ["Say", "Dial"]
    assert root[0].text == HOLD_LINE
    conf = root.find("Dial/Conference")
    assert conf is not None and conf.text == ROOM
    # The caller waits (hold music) until staff join; their hang-up ends the conference.
    assert conf.attrib["startConferenceOnEnter"] == "false"
    assert conf.attrib["endConferenceOnExit"] == "true"
    # We hear when the caller leaves, so a hang-up on hold stops the front desk call.
    assert conf.attrib["statusCallback"] == f"{PUBLIC}/twilio/warm/conference?room={ROOM}"
    assert conf.attrib["statusCallbackEvent"] == "leave end"


def test_front_desk_is_called_and_briefed_with_a_keypress_to_accept() -> None:
    client = twilio()
    warm = started(client)
    kwargs = client.calls.create_async.await_args.kwargs
    assert kwargs["to"] == CLINIC.escalation.handoff_number
    assert kwargs["from_"] == SETTINGS.phone_number
    assert kwargs["timeout"] == warm_module.STAFF_RING_S
    assert kwargs["status_callback"] == f"{PUBLIC}/twilio/warm/status?room={ROOM}"
    assert kwargs["status_callback_event"] == ["answered", "completed"]
    root = ET.fromstring(kwargs["twiml"])
    gather = root.find("Gather")
    assert gather is not None
    assert gather.attrib["action"] == f"{PUBLIC}/twilio/warm/accept?room={ROOM}"
    assert gather.attrib["numDigits"] == "1"
    say = gather.find("Say")
    assert say is not None and say.text == f"{BRIEFING} Press 1 to take the call."
    assert [c.tag for c in root][-1] == "Hangup"  # no key press: hang up, which falls back
    room = run(warm.store.get(ROOM))
    assert room is not None and room.staff_sid == STAFF


def test_if_the_front_desk_cannot_be_called_the_caller_gets_the_cold_transfer() -> None:
    client = twilio(create_fails=True)
    started(client)
    fallback = twiml(client.calls.updates(CALLER)[1])
    assert [c.tag for c in fallback] == ["Say", "Dial"]
    assert fallback[0].text == FALLBACK_LINE
    assert [(n.tag, n.text) for n in fallback[1]] == [("Number", CLINIC.escalation.handoff_number)]


def test_if_the_caller_cannot_be_moved_nobody_is_called_and_the_flow_hears_it() -> None:
    client = twilio(update_fails=True)
    store = MemoryWarmStore()
    with pytest.raises(RuntimeError):
        started(client, store)
    client.calls.create_async.assert_not_awaited()
    assert store.rooms == {}


def test_the_transfer_survives_the_pipeline_being_cancelled() -> None:
    # Moving the caller closes our media stream, which cancels the code that asked for it.
    client = twilio()

    async def slow_update(**_: Any) -> None:
        await asyncio.sleep(0.05)

    client.calls(CALLER).update_async = AsyncMock(side_effect=slow_update)
    warm = WarmTransfers(client, SETTINGS, CLINIC)

    async def go() -> None:
        task = asyncio.create_task(warm.for_call(CALLER, str(uuid.uuid4()))(BRIEFING))
        await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.sleep(0.2)

    run(go())
    client.calls.create_async.assert_awaited_once()


# -- accept and fallback ----------------------------------------------------------------------


def test_pressing_1_joins_the_caller_and_says_goodbye_when_they_hang_up() -> None:
    warm = started(twilio())
    root = ET.fromstring(run(warm.accept(ROOM, "1")))
    assert [c.tag for c in root] == ["Say", "Dial", "Say", "Hangup"]
    conf = root.find("Dial/Conference")
    assert conf is not None and conf.text == ROOM
    assert conf.attrib["startConferenceOnEnter"] == "true"  # ends the caller's hold
    assert root[2].text == DISCONNECTED  # plays once the conference ends
    again = ET.fromstring(run(warm.accept(ROOM, "1")))
    assert again.find("Dial") is None  # only once


@pytest.mark.parametrize("status", ["no-answer", "busy", "failed", "completed"])
def test_no_answer_or_no_keypress_falls_back_to_cold_transfer_once(status: str) -> None:
    client = twilio()
    warm = started(client)
    run(warm.staff_call_event(ROOM, status))
    run(warm.staff_call_event(ROOM, status))
    updates = client.calls.updates(CALLER)
    assert len(updates) == 2  # hold, then one fallback
    assert twiml(updates[1])[0].text == FALLBACK_LINE


def test_a_staff_member_who_declines_triggers_the_fallback() -> None:
    client = twilio()
    warm = started(client)
    assert ET.fromstring(run(warm.accept(ROOM, "9"))).find("Hangup") is not None
    run(warm.staff_call_event(ROOM, "completed"))
    assert len(client.calls.updates(CALLER)) == 2


def test_after_a_connected_call_ends_there_is_no_fallback() -> None:
    client = twilio()
    warm = started(client)
    run(warm.accept(ROOM, "1"))
    run(warm.staff_call_event(ROOM, "completed"))
    run(warm.conference_event(ROOM, "participant-leave", CALLER))
    assert len(client.calls.updates(CALLER)) == 1
    assert client.calls.updates(STAFF) == []  # their own TwiML says the caller left


def test_unknown_rooms_are_ignored() -> None:
    client = twilio()
    warm = WarmTransfers(client, SETTINGS, CLINIC)
    assert ET.fromstring(run(warm.accept("rl-CAnope", "1"))).find("Dial") is None
    run(warm.staff_call_event("rl-CAnope", "no-answer"))
    run(warm.conference_event("rl-CAnope", "participant-leave", "CAx"))
    assert client.calls.by_sid == {}


def test_a_failed_cold_fallback_is_logged_and_never_retried() -> None:
    # Twilio refuses to move the caller (they hung up at the same moment): no crash, and a
    # second no-answer event doesn't try again.
    client = twilio()
    warm = started(client)
    client.calls(CALLER).update_async.side_effect = RuntimeError("twilio 404")
    run(warm.staff_call_event(ROOM, "no-answer"))
    run(warm.staff_call_event(ROOM, "no-answer"))
    assert len(client.calls.updates(CALLER)) == 2  # hold, then the one failed fallback


def test_pressing_1_as_the_caller_hangs_up_says_they_disconnected() -> None:
    # The race: the caller leaves between the keypress arriving and the accept being claimed.
    class HangUpDuringAccept(MemoryWarmStore):
        async def claim_accept(self, name: str) -> bool:
            await self.mark_caller_gone(name)
            return await super().claim_accept(name)

    client = twilio()
    warm = started(client, HangUpDuringAccept())
    root = ET.fromstring(run(warm.accept(ROOM, "1")))
    assert root.find("Dial") is None and root[0].text == DISCONNECTED


# -- the caller hangs up on hold --------------------------------------------------------------


def test_caller_hangs_up_while_the_front_desk_is_ringing_cancels_that_call() -> None:
    client = twilio()
    warm = started(client)
    run(warm.conference_event(ROOM, "participant-leave", CALLER))
    assert client.calls.updates(STAFF) == [{"status": "canceled"}]
    # Then the staff call ends unanswered: no cold transfer for a caller who's gone.
    run(warm.staff_call_event(ROOM, "canceled"))
    assert len(client.calls.updates(CALLER)) == 1


def test_if_the_front_desk_call_cannot_be_stopped_the_hang_up_is_still_recorded() -> None:
    client = twilio()
    warm = started(client)
    client.calls(STAFF).update_async.side_effect = RuntimeError("twilio 500")
    run(warm.conference_event(ROOM, "participant-leave", CALLER))  # logged, not raised
    run(warm.staff_call_event(ROOM, "completed"))
    assert len(client.calls.updates(CALLER)) == 1  # still no cold transfer for nobody


def test_caller_hangs_up_while_staff_hear_the_briefing() -> None:
    client = twilio()
    warm = started(client)
    run(warm.staff_call_event(ROOM, "in-progress"))  # answered, not yet pressed 1
    run(warm.conference_event(ROOM, "participant-leave", CALLER))
    [stop] = client.calls.updates(STAFF)
    root = twiml(stop)
    assert [c.tag for c in root] == ["Say", "Hangup"] and root[0].text == DISCONNECTED
    # Pressing 1 afterwards doesn't join an empty conference.
    late = ET.fromstring(run(warm.accept(ROOM, "1")))
    assert late.find("Dial") is None and late[0].text == DISCONNECTED
    run(warm.staff_call_event(ROOM, "completed"))
    assert len(client.calls.updates(CALLER)) == 1


def test_caller_hangs_up_after_staff_joined_leaves_it_to_the_staff_twiml() -> None:
    client = twilio()
    warm = started(client)
    run(warm.staff_call_event(ROOM, "in-progress"))
    join = ET.fromstring(run(warm.accept(ROOM, "1")))
    run(warm.conference_event(ROOM, "participant-leave", CALLER))
    run(warm.conference_event(ROOM, "conference-end", ""))
    assert client.calls.updates(STAFF) == []  # nothing to cancel...
    assert join[2].text == DISCONNECTED  # ...their TwiML says it after the conference ends


def test_another_participant_leaving_is_not_the_caller() -> None:
    client = twilio()
    warm = started(client)
    run(warm.conference_event(ROOM, "participant-leave", "CAsomeone-else"))
    assert client.calls.updates(STAFF) == []
    room = run(warm.store.get(ROOM))
    assert room is not None and not room.caller_gone


def test_caller_leaves_before_the_staff_call_id_is_known() -> None:
    """The race: the caller hangs up while Twilio is still creating the front desk call."""
    client = twilio()
    warm = WarmTransfers(client, SETTINGS, CLINIC)
    created = asyncio.Event()

    async def slow_create(**_: Any) -> SimpleNamespace:
        created.set()
        await asyncio.sleep(0.05)  # meanwhile the caller hangs up
        return SimpleNamespace(sid=STAFF)

    client.calls.create_async = AsyncMock(side_effect=slow_create)

    async def go() -> None:
        transfer = asyncio.create_task(warm.start(CALLER, str(uuid.uuid4()), BRIEFING))
        await created.wait()
        await warm.conference_event(ROOM, "participant-leave", CALLER)
        assert client.calls.updates(STAFF) == []  # no id yet: nothing to cancel
        await transfer

    run(go())
    assert client.calls.updates(STAFF) == [{"status": "canceled"}]  # cancelled once known


def test_caller_leaving_after_the_cold_fallback_is_not_a_hang_up_on_hold() -> None:
    client = twilio()
    warm = started(client)
    run(warm.staff_call_event(ROOM, "no-answer"))  # fallback moves the caller out
    run(warm.conference_event(ROOM, "participant-leave", CALLER))
    assert client.calls.updates(STAFF) == []


# -- webhooks ---------------------------------------------------------------------------------


@pytest.fixture
def app() -> tuple[TestClient, SimpleNamespace]:
    client = twilio()
    test_client = TestClient(
        create_app(
            CLINIC, {}, twilio=SETTINGS, twilio_client=client, services=FakeProviders(),
            clip=NoRenderClip(),
        )
    )  # fmt: skip
    return test_client, client


def _begin(test_client: TestClient) -> WarmTransfers:
    warm = test_client.app.state.warm_transfers  # type: ignore[attr-defined]
    assert isinstance(warm, WarmTransfers)
    test_client.portal.call(warm.start, CALLER, str(uuid.uuid4()), BRIEFING)  # type: ignore[union-attr]
    return warm


def test_webhooks_need_twilios_signature(app: tuple[TestClient, SimpleNamespace]) -> None:
    test_client, client = app
    with test_client:
        _begin(test_client)
        for path, form in (
            ("accept", {"Digits": "1"}),
            ("status", {"CallStatus": "no-answer"}),
            ("conference", {"StatusCallbackEvent": "participant-leave", "CallSid": CALLER}),
        ):
            res = test_client.post(f"/twilio/warm/{path}?room={ROOM}", data=form)
            assert res.status_code == 403, path
        assert len(client.calls.updates(CALLER)) == 1  # only the hold
        assert client.calls.updates(STAFF) == []


def test_signed_webhooks_drive_the_transfer(app: tuple[TestClient, SimpleNamespace]) -> None:
    test_client, client = app
    with test_client:
        _begin(test_client)
        res = _signed_post(test_client, f"/twilio/warm/accept?room={ROOM}", {"Digits": "1"})
        assert ET.fromstring(res.text).find("Dial/Conference") is not None
        path = f"/twilio/warm/conference?room={ROOM}"
        form = {"StatusCallbackEvent": "participant-leave", "CallSid": CALLER}
        assert _signed_post(test_client, path, form).status_code == 204
        status = f"/twilio/warm/status?room={ROOM}"
        assert _signed_post(test_client, status, {"CallStatus": "completed"}).status_code == 204
    assert len(client.calls.updates(CALLER)) == 1


def test_server_uses_postgres_for_warm_state_when_it_has_a_database() -> None:
    app = create_app(
        CLINIC, {"DATABASE_URL": "postgresql://unused"}, twilio=SETTINGS, twilio_client=twilio(),
        services=FakeProviders(), clip=NoRenderClip(),
    )  # fmt: skip
    assert isinstance(app.state.warm_transfers.store, PostgresWarmStore)


# -- restart (real Postgres) ------------------------------------------------------------------


@pytest.fixture
def pg_store() -> Any:
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        pytest.fail("DATABASE_URL not set; run via `make test` after `make up && make seed`")
    yield PostgresWarmStore(dsn)
    with psycopg.connect(dsn) as conn:
        conn.execute("delete from call_sessions where customer_id = 'clinic-demo'"
                     " and call_id in (select call_id from warm_transfers where room = %s)", (ROOM,))  # fmt: skip
        conn.execute("delete from warm_transfers where room = %s", (ROOM,))


@pytest.mark.db
def test_a_restart_mid_transfer_still_connects_or_falls_back_once(
    pg_store: PostgresWarmStore,
) -> None:
    client = twilio()
    started(client, pg_store)  # process 1 puts the caller on hold and calls the front desk

    # Process 1 dies. Process 2 has nothing in memory, only the database.
    after_restart = WarmTransfers(client, SETTINGS, CLINIC, PostgresWarmStore(pg_store._dsn))
    room = run(after_restart.store.get(ROOM))
    assert room is not None and room.staff_sid == STAFF and room.caller_sid == CALLER
    run(after_restart.staff_call_event(ROOM, "no-answer"))
    # A third process getting a duplicate callback can't fall back again.
    another = WarmTransfers(client, SETTINGS, CLINIC, PostgresWarmStore(pg_store._dsn))
    run(another.staff_call_event(ROOM, "no-answer"))
    assert len(client.calls.updates(CALLER)) == 2  # hold, one fallback
    assert ET.fromstring(run(another.accept(ROOM, "1"))).find("Dial") is None


@pytest.mark.db
def test_a_restart_mid_transfer_still_handles_a_hang_up(pg_store: PostgresWarmStore) -> None:
    client = twilio()
    started(client, pg_store)
    run(WarmTransfers(client, SETTINGS, CLINIC, pg_store).staff_call_event(ROOM, "in-progress"))
    after_restart = WarmTransfers(client, SETTINGS, CLINIC, PostgresWarmStore(pg_store._dsn))
    run(after_restart.conference_event(ROOM, "participant-leave", CALLER))
    [stop] = client.calls.updates(STAFF)
    assert twiml(stop)[0].text == DISCONNECTED


@pytest.mark.db
def test_warm_transfer_row_survives_the_gateway_being_down(pg_store: PostgresWarmStore) -> None:
    # No tool call made the session row (gateway down): the transfer still records itself.
    call_id = str(uuid.uuid4())
    warm = WarmTransfers(twilio(), SETTINGS, CLINIC, pg_store)
    run(warm.start(CALLER, call_id, BRIEFING))
    with psycopg.connect(pg_store._dsn) as conn:
        row = conn.execute(
            "select w.room, s.customer_id from warm_transfers w"
            " join call_sessions s using (call_id) where w.call_id = %s",
            (call_id,),
        ).fetchone()
    assert row == (ROOM, "clinic-demo")
