"""Warm transfer through a Twilio conference (D24).

1. The caller's call is redirected into a conference named after it, on hold music. That ends
   our media stream: Ava's part of the call is over.
2. Twilio calls the front desk and speaks Ava's briefing (redacted, see flows.briefing), then
   asks them to press 1. A key press, not just "answered", so voicemail can't take the call.
3. On 1 they join the conference and the caller is connected. Busy, no answer, no key press,
   or a failed dial: the caller is pulled out of hold into the cold transfer (D19), which
   dials the front desk directly and apologizes if nobody answers.

State is in memory (one server process); see D24 for what that costs.
"""

import asyncio
from dataclasses import dataclass
from typing import Any

from loguru import logger
from twilio.twiml.voice_response import Dial, VoiceResponse

from voice_runtime.config import Deployment
from voice_runtime.flows import WarmTransfer
from voice_runtime.phone import TwilioSettings, transfer_twiml

ACCEPT_PATH = "/twilio/warm/accept"
STATUS_PATH = "/twilio/warm/status"
HOLD_LINE = "Please hold while I connect you with the front desk."
FALLBACK_LINE = "Sorry for the wait. I'm putting you through to the front desk line now."
STAFF_RING_S = 25
KEYPRESS_S = 8
DONE_STATUSES = {"completed", "busy", "no-answer", "failed", "canceled"}


@dataclass
class Room:
    name: str
    caller_sid: str
    accepted: bool = False
    settled: bool = False  # connected, or handed to the cold transfer: nothing more to do


def room_name(caller_sid: str) -> str:
    return f"rl-{caller_sid}"


def hold_twiml(room: str) -> str:
    """The caller waits in the conference (Twilio's default hold music) until staff join."""
    response = VoiceResponse()
    response.say(HOLD_LINE)
    dial = Dial()
    dial.conference(room, start_conference_on_enter=False, end_conference_on_exit=True, beep=False)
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
    return str(response)


def goodbye_twiml(text: str) -> str:
    response = VoiceResponse()
    response.say(text)
    response.hangup()
    return str(response)


class WarmTransfers:
    """Lives as long as the server: a transfer outlives the media stream it started on."""

    def __init__(self, client: Any, settings: TwilioSettings, d: Deployment) -> None:
        self.client, self._settings, self._d = client, settings, d  # client: set at startup
        self.rooms: dict[str, Room] = {}
        self._tasks: set[asyncio.Task[None]] = set()

    def for_call(self, caller_sid: str) -> WarmTransfer:
        async def warm(briefing: str) -> None:
            # Shielded: moving the caller closes our stream, which cancels the pipeline that
            # called us; the transfer must finish anyway.
            await asyncio.shield(self._spawn(self.start(caller_sid, briefing)))

        return warm

    def _spawn(self, coro: Any) -> asyncio.Task[None]:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def start(self, caller_sid: str, briefing: str) -> None:
        room = Room(room_name(caller_sid), caller_sid)
        self.rooms[room.name] = room
        try:
            await self.client.calls(caller_sid).update_async(twiml=hold_twiml(room.name))
        except Exception:
            self.rooms.pop(room.name, None)
            raise  # still on our stream: the flow tells the caller it couldn't connect them
        logger.info("caller on hold for warm transfer", room=room.name)
        try:
            await self.client.calls.create_async(
                to=self._d.escalation.handoff_number,
                from_=self._settings.phone_number,
                twiml=briefing_twiml(self._settings, room.name, briefing),
                timeout=STAFF_RING_S,
                status_callback=f"{self._settings.public_url}{STATUS_PATH}?room={room.name}",
                status_callback_event=["completed"],
                status_callback_method="POST",
            )
        except Exception as e:
            logger.error("couldn't call the front desk; cold transfer", error=type(e).__name__)
            await self.fall_back(room)

    async def fall_back(self, room: Room) -> None:
        if room.settled:
            return
        room.settled = True
        try:
            twiml = transfer_twiml(self._settings, self._d, FALLBACK_LINE)
            await self.client.calls(room.caller_sid).update_async(twiml=twiml)
            logger.info("warm transfer fell back to cold", room=room.name)
        except Exception as e:  # the caller may have hung up while on hold
            logger.error("cold fallback failed", room=room.name, error=type(e).__name__)
        finally:
            self.rooms.pop(room.name, None)

    def accept(self, room_id: str, digits: str) -> str:
        room = self.rooms.get(room_id)
        if room is None or room.settled:
            return goodbye_twiml("The caller has already been sent to the front desk line.")
        if digits != "1":
            return goodbye_twiml("Okay. The caller will be sent to the front desk line.")
        room.accepted = room.settled = True
        logger.info("front desk accepted warm transfer", room=room.name)
        return staff_join_twiml(room.name)

    async def staff_call_ended(self, room_id: str, status: str) -> None:
        room = self.rooms.get(room_id)
        if room is None or status not in DONE_STATUSES:
            return
        if room.accepted:
            self.rooms.pop(room_id, None)  # they talked; the conference ended with them
            return
        logger.info("front desk didn't take the call", room=room_id, status=status)
        await self.fall_back(room)
