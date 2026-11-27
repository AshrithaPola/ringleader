"""Warm transfer through a Twilio conference (D24, D25).

1. The caller's call is redirected into a conference named after it, on hold music. That ends
   our media stream: Ava's part of the call is over.
2. Twilio calls the front desk and speaks Ava's briefing (redacted, see flows.briefing), then
   asks them to press 1. A key press, not just "answered", so voicemail can't take the call.
3. On 1 they join the conference and the caller is connected. Busy, no answer, no key press,
   or a failed dial: the caller is pulled out of hold into the cold transfer (D19), which
   dials the front desk directly and apologizes if nobody answers.
4. If the caller hangs up while on hold, the front desk call is cancelled (still ringing) or
   told "the caller has disconnected" (answered); staff who already joined hear the same when
   the conference ends.

State lives in a WarmStore: Postgres in production (survives a restart, shared by replicas),
memory in tests. Every transition is a conditional update, so it happens at most once.
"""

import asyncio
from dataclasses import dataclass
from typing import Any, Protocol

import psycopg
from loguru import logger
from twilio.twiml.voice_response import Dial, VoiceResponse

from voice_runtime.config import Deployment
from voice_runtime.flows import WarmTransfer
from voice_runtime.observability import TRANSFERS
from voice_runtime.phone import TwilioSettings, transfer_twiml

ACCEPT_PATH = "/twilio/warm/accept"
STATUS_PATH = "/twilio/warm/status"
CONFERENCE_PATH = "/twilio/warm/conference"
HOLD_LINE = "Please hold while I connect you with the front desk."
FALLBACK_LINE = "Sorry for the wait. I'm putting you through to the front desk line now."
DISCONNECTED = "The caller has disconnected. Goodbye."
STAFF_RING_S = 25
KEYPRESS_S = 8
DONE_STATUSES = {"completed", "busy", "no-answer", "failed", "canceled"}


@dataclass
class Room:
    name: str
    call_id: str
    customer_id: str
    caller_sid: str
    staff_sid: str | None = None
    staff_answered: bool = False
    accepted: bool = False
    settled: bool = False  # connected, or handed to the cold transfer
    caller_gone: bool = False  # caller hung up while on hold


class WarmStore(Protocol):
    """Each claim_* / mark_* is atomic and returns whether this caller won it."""

    async def create(self, room: Room) -> None: ...
    async def get(self, name: str) -> Room | None: ...
    async def set_staff(self, name: str, staff_sid: str) -> None: ...
    async def mark_staff_answered(self, name: str) -> None: ...
    async def claim_accept(self, name: str) -> bool: ...
    async def claim_fallback(self, name: str) -> Room | None: ...
    async def mark_caller_gone(self, name: str) -> Room | None: ...
    async def delete(self, name: str) -> None: ...


class MemoryWarmStore:
    """One process, lost on restart: for tests and a runtime without DATABASE_URL."""

    def __init__(self) -> None:
        self.rooms: dict[str, Room] = {}

    async def create(self, room: Room) -> None:
        self.rooms[room.name] = room

    async def get(self, name: str) -> Room | None:
        return self.rooms.get(name)

    async def set_staff(self, name: str, staff_sid: str) -> None:
        if room := self.rooms.get(name):
            room.staff_sid = staff_sid

    async def mark_staff_answered(self, name: str) -> None:
        if room := self.rooms.get(name):
            room.staff_answered = True

    async def claim_accept(self, name: str) -> bool:
        room = self.rooms.get(name)
        if room is None or room.settled or room.caller_gone:
            return False
        room.accepted = room.settled = True
        return True

    async def claim_fallback(self, name: str) -> Room | None:
        room = self.rooms.get(name)
        if room is None or room.settled or room.caller_gone:
            return None
        room.settled = True
        return room

    async def mark_caller_gone(self, name: str) -> Room | None:
        room = self.rooms.get(name)
        if room is None or room.caller_gone:
            return None
        room.caller_gone = True
        return room

    async def delete(self, name: str) -> None:
        self.rooms.pop(name, None)


_COLUMNS = (
    "room, call_id::text, customer_id, caller_sid, staff_sid, staff_answered, accepted,"
    " settled, caller_gone"
)


class PostgresWarmStore:
    """warm_transfers (migration 4). Blocking psycopg in a thread, like transcripts (D15)."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn

    def _run(self, sql: str, params: tuple[Any, ...]) -> tuple[Any, ...] | None:
        with psycopg.connect(self._dsn, autocommit=True) as conn:
            cur = conn.execute(sql, params)
            return cur.fetchone() if cur.description else None

    async def _one(self, sql: str, *params: Any) -> Room | None:
        row = await asyncio.to_thread(self._run, sql, params)
        return Room(*row) if row else None

    def _create(self, room: Room) -> None:
        with psycopg.connect(self._dsn) as conn, conn.transaction():
            # Normally the escalate_to_human tool call made the session row; if the gateway
            # was down, the transfer must still work, so make sure it exists.
            conn.execute(
                "insert into call_sessions (call_id, customer_id) values (%s, %s)"
                " on conflict (call_id) do nothing",
                (room.call_id, room.customer_id),
            )
            conn.execute(
                "insert into warm_transfers (room, call_id, customer_id, caller_sid)"
                " values (%s, %s, %s, %s) on conflict (room) do nothing",
                (room.name, room.call_id, room.customer_id, room.caller_sid),
            )

    async def create(self, room: Room) -> None:
        await asyncio.to_thread(self._create, room)

    async def get(self, name: str) -> Room | None:
        return await self._one(f"select {_COLUMNS} from warm_transfers where room = %s", name)

    async def set_staff(self, name: str, staff_sid: str) -> None:
        await self._one(
            "update warm_transfers set staff_sid = %s, updated_at = now() where room = %s",
            staff_sid,
            name,
        )

    async def mark_staff_answered(self, name: str) -> None:
        await self._one(
            "update warm_transfers set staff_answered = true, updated_at = now() where room = %s",
            name,
        )

    async def claim_accept(self, name: str) -> bool:
        won = await self._one(
            "update warm_transfers set accepted = true, settled = true, updated_at = now()"
            f" where room = %s and not settled and not caller_gone returning {_COLUMNS}",
            name,
        )
        return won is not None

    async def claim_fallback(self, name: str) -> Room | None:
        return await self._one(
            "update warm_transfers set settled = true, updated_at = now()"
            f" where room = %s and not settled and not caller_gone returning {_COLUMNS}",
            name,
        )

    async def mark_caller_gone(self, name: str) -> Room | None:
        return await self._one(
            "update warm_transfers set caller_gone = true, updated_at = now()"
            f" where room = %s and not caller_gone returning {_COLUMNS}",
            name,
        )

    async def delete(self, name: str) -> None:
        await self._one("delete from warm_transfers where room = %s", name)


def room_name(caller_sid: str) -> str:
    return f"rl-{caller_sid}"


def hold_twiml(settings: TwilioSettings, room: str) -> str:
    """The caller waits in the conference (Twilio's default hold music) until staff join."""
    response = VoiceResponse()
    response.say(HOLD_LINE)
    dial = Dial()
    dial.conference(
        room,
        start_conference_on_enter=False,
        end_conference_on_exit=True,
        beep=False,
        status_callback=f"{settings.public_url}{CONFERENCE_PATH}?room={room}",
        status_callback_event="leave end",
        status_callback_method="POST",
    )
    response.append(dial)
    return str(response)


def briefing_twiml(settings: TwilioSettings, room: str, briefing: str) -> str:
    response = VoiceResponse()
    gather = response.gather(
        num_digits=1,
        action=f"{settings.public_url}{ACCEPT_PATH}?room={room}",
        method="POST",
        timeout=KEYPRESS_S,
    )
    gather.say(f"{briefing} Press 1 to take the call.", loop=2)
    response.say("No key pressed. The caller will be sent to the front desk line. Goodbye.")
    response.hangup()
    return str(response)


def staff_join_twiml(room: str) -> str:
    response = VoiceResponse()
    response.say("Connecting you now.")
    dial = Dial()
    dial.conference(room, start_conference_on_enter=True, end_conference_on_exit=True, beep=False)
    response.append(dial)
    # Runs when the conference ends, i.e. when the caller hangs up.
    response.say(DISCONNECTED)
    response.hangup()
    return str(response)


def goodbye_twiml(text: str) -> str:
    response = VoiceResponse()
    response.say(text)
    response.hangup()
    return str(response)


class WarmTransfers:
    """Lives as long as the server: a transfer outlives the media stream it started on."""

    def __init__(
        self,
        client: Any,
        settings: TwilioSettings,
        d: Deployment,
        store: WarmStore | None = None,
    ) -> None:
        self.client, self._settings, self._d = client, settings, d  # client: set at startup
        self.store: WarmStore = store or MemoryWarmStore()
        self._tasks: set[asyncio.Task[None]] = set()

    def for_call(self, caller_sid: str, call_id: str) -> WarmTransfer:
        async def warm(briefing: str) -> None:
            # Shielded: moving the caller closes our stream, which cancels the pipeline that
            # called us; the transfer must finish anyway.
            await asyncio.shield(self._spawn(self.start(caller_sid, call_id, briefing)))

        return warm

    def _spawn(self, coro: Any) -> asyncio.Task[None]:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def start(self, caller_sid: str, call_id: str, briefing: str) -> None:
        room = Room(room_name(caller_sid), call_id, self._d.customer.id, caller_sid)
        await self.store.create(room)
        try:
            twiml = hold_twiml(self._settings, room.name)
            await self.client.calls(caller_sid).update_async(twiml=twiml)
        except Exception:
            await self.store.delete(room.name)
            raise  # still on our stream: the flow tells the caller it couldn't connect them
        logger.info("caller on hold for warm transfer", room=room.name)
        TRANSFERS.labels(self._d.customer.id, "warm", "started").inc()
        try:
            staff = await self.client.calls.create_async(
                to=self._d.escalation.handoff_number,
                from_=self._settings.phone_number,
                twiml=briefing_twiml(self._settings, room.name, briefing),
                timeout=STAFF_RING_S,
                status_callback=f"{self._settings.public_url}{STATUS_PATH}?room={room.name}",
                status_callback_event=["answered", "completed"],
                status_callback_method="POST",
            )
        except Exception as e:
            logger.error("couldn't call the front desk; cold transfer", error=type(e).__name__)
            await self.fall_back(room.name)
            return
        sid = getattr(staff, "sid", None)
        if isinstance(sid, str):
            await self.store.set_staff(room.name, sid)
            latest = await self.store.get(room.name)
            if latest and latest.caller_gone:  # they hung up before we knew the staff call
                await self._stop_staff_call(latest)

    async def fall_back(self, name: str) -> None:
        room = await self.store.claim_fallback(name)
        if room is None:
            return  # already connected, already fallen back, or the caller left
        try:
            twiml = transfer_twiml(self._settings, self._d, FALLBACK_LINE)
            await self.client.calls(room.caller_sid).update_async(twiml=twiml)
            logger.info("warm transfer fell back to cold", room=name)
            TRANSFERS.labels(self._d.customer.id, "warm", "fallback").inc()
        except Exception as e:  # the caller may have hung up at the same moment
            logger.error("cold fallback failed", room=name, error=type(e).__name__)

    async def accept(self, name: str, digits: str) -> str:
        room = await self.store.get(name)
        if room is None:
            return goodbye_twiml("This transfer has ended. Goodbye.")
        if room.caller_gone:
            return goodbye_twiml(DISCONNECTED)
        if digits != "1":
            return goodbye_twiml("Okay. The caller will be sent to the front desk line.")
        if not await self.store.claim_accept(name):
            room = await self.store.get(name)
            if room and room.caller_gone:
                return goodbye_twiml(DISCONNECTED)
            return goodbye_twiml("The caller has already been sent to the front desk line.")
        logger.info("front desk accepted warm transfer", room=name)
        TRANSFERS.labels(self._d.customer.id, "warm", "connected").inc()
        return staff_join_twiml(name)

    async def staff_call_event(self, name: str, status: str) -> None:
        """The front desk call's status callback: answered, or finished."""
        if status == "in-progress":
            await self.store.mark_staff_answered(name)
            return
        if status not in DONE_STATUSES:
            return
        room = await self.store.get(name)
        if room is None or room.accepted or room.caller_gone:
            return  # they talked, or there's nobody left to transfer
        logger.info("front desk didn't take the call", room=name, status=status)
        await self.fall_back(name)

    async def conference_event(self, name: str, event: str, call_sid: str) -> None:
        """Conference status callback. Only the caller leaving (or the room ending) matters."""
        room = await self.store.get(name)
        if room is None:
            return
        caller_left = (event == "participant-leave" and call_sid == room.caller_sid) or (
            event == "conference-end" and not room.accepted
        )
        if not caller_left:
            return
        gone = await self.store.mark_caller_gone(name)
        if gone is None or gone.settled:
            return  # already handled, or staff joined (their TwiML says goodbye)
        logger.info("caller hung up on hold", room=name, staff_answered=gone.staff_answered)
        TRANSFERS.labels(self._d.customer.id, "warm", "caller_gone").inc()
        await self._stop_staff_call(gone)

    async def _stop_staff_call(self, gone: Room) -> None:
        if not gone.staff_sid:
            return  # not created yet: start() checks again once it knows the call
        try:
            staff = self.client.calls(gone.staff_sid)
            if gone.staff_answered:
                await staff.update_async(twiml=goodbye_twiml(DISCONNECTED))
            else:
                await staff.update_async(status="canceled")  # still ringing
        except Exception as e:
            logger.error(
                "couldn't stop the front desk call", room=gone.name, error=type(e).__name__
            )
