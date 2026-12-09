"""Twilio phone calls: signed webhooks, the media stream and transfer to a person.

Call flow:
1. Twilio POSTs /twilio/voice (signature checked) and we answer with TwiML that connects the
   call's audio to the /twilio/stream WebSocket.
2. Twilio <Stream> URLs can't carry a query string, and the stream spends provider credits, so
   the TwiML passes a short-lived token (HMAC of the call SID) that the stream must present.
3. To transfer, we replace the live call's TwiML through the REST API: say the handoff line,
   then dial the front desk. Twilio speaks the line, so it works even when our TTS is down.

Development only (D73): a Twilio trial account sends /twilio/voice with no signature at all.
With TWILIO_UNSIGNED_DEV_FALLBACK=1 (refused unless RINGLEADER_ENV=development), such a
request is accepted only if the REST API shows its CallSid as a fresh, live call on our
account and number. Every other webhook, and every signed request, is checked as before.
"""

import asyncio
import hmac
import json
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from loguru import logger
from pipecat.serializers.twilio import TwilioFrameSerializer
from pipecat.transports.websocket.fastapi import (
    FastAPIWebsocketParams,
    FastAPIWebsocketTransport,
)
from twilio.request_validator import RequestValidator
from twilio.twiml.voice_response import Connect, Dial, VoiceResponse

from postcall_models.codec import is_production
from voice_runtime.config import Deployment
from voice_runtime.failures import APOLOGY, CALL_BACK, Transfer

VOICE_PATH = "/twilio/voice"
STREAM_PATH = "/twilio/stream"
DIAL_RESULT_PATH = "/twilio/dial-result"
SAMPLE_RATE = 8000  # Twilio media streams are 8 kHz mu-law
TOKEN_TTL_S = 120  # Twilio opens the stream within seconds of fetching the TwiML
START_TIMEOUT_S = 10
E164 = re.compile(r"\+[1-9][0-9]{6,14}")
DIAL_TIMEOUT_S = 25  # how long the front desk phone rings
NO_ANSWER = f"Sorry, no one could take your call. {CALL_BACK}"
UNSIGNED_DEV_FALLBACK = "TWILIO_UNSIGNED_DEV_FALLBACK"
UNSIGNED_MAX_AGE_S = 60  # an unsigned webhook's call must have been created this recently
LIVE_CALL = frozenset({"queued", "ringing", "in-progress"})
CALL_SID = re.compile(r"CA[0-9a-f]{32}")


@dataclass(frozen=True)
class TwilioSettings:
    account_sid: str
    auth_token: str = field(repr=False)
    public_url: str  # https://host, as Twilio reaches us; signatures are computed over it
    phone_number: str  # our Twilio number: the caller ID when we call the front desk
    unsigned_dev_fallback: bool = False  # D73; development only, never in production

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "TwilioSettings":
        names = (
            "TWILIO_ACCOUNT_SID",
            "TWILIO_AUTH_TOKEN",
            "PUBLIC_BASE_URL",
            "TWILIO_PHONE_NUMBER",
        )
        missing = [n for n in names if not env.get(n, "").strip()]
        if missing:
            raise SettingsError(f"missing settings: {', '.join(missing)}")
        sid, token, url, number = (env[n].strip() for n in names)
        if not re.fullmatch(r"\+[1-9][0-9]{6,14}", number):
            raise SettingsError("TWILIO_PHONE_NUMBER must be E.164, e.g. +12025550100")
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.netloc or parts.path.strip("/") or parts.query:
            raise SettingsError(
                "PUBLIC_BASE_URL must be https://<host> with no path, e.g. "
                "https://example.ngrok-free.app"
            )
        fallback = env.get(UNSIGNED_DEV_FALLBACK, "").strip()
        if fallback not in ("", "0", "1"):
            raise SettingsError(f"{UNSIGNED_DEV_FALLBACK} must be 1 or unset")
        if fallback == "1" and is_production(env):
            raise SettingsError(
                f"{UNSIGNED_DEV_FALLBACK}=1 accepts unsigned Twilio webhooks and is for "
                "development only: it needs RINGLEADER_ENV=development"
            )
        return cls(sid, token, f"https://{parts.netloc}", number, fallback == "1")

    @property
    def stream_url(self) -> str:
        return "wss://" + self.public_url.removeprefix("https://") + STREAM_PATH


class SettingsError(ValueError):
    pass


def stream_token(secret: str, call_sid: str, expires: int, caller: str = "") -> str:
    """caller: the calling number, bound into the token so the stream can't be told another (D41)."""
    message = f"{call_sid}:{caller}:{expires}" if caller else f"{call_sid}:{expires}"
    mac = hmac.new(secret.encode(), message.encode(), sha256).hexdigest()
    return f"{expires}.{mac}"


def valid_stream_token(
    secret: str, call_sid: str, token: str, now: float, caller: str = ""
) -> bool:
    expires, _, _ = token.partition(".")
    if not (expires.isascii() and expires.isdigit()) or int(expires) < now:
        return False
    expected = stream_token(secret, call_sid, int(expires), caller)
    return hmac.compare_digest(expected.encode(), token.encode())


def caller_number(raw: str | None) -> str:
    """Twilio's From when it is a real E.164 number; "" for anonymous, client: or sip: callers."""
    return raw if raw and E164.fullmatch(raw) else ""


def voice_twiml(settings: TwilioSettings, call_sid: str, now: float, caller: str = "") -> str:
    """caller: the signed webhook's From, passed to the stream for the context prefetch (D41)."""
    connect = Connect()
    stream = connect.stream(url=settings.stream_url)
    token = stream_token(settings.auth_token, call_sid, int(now) + TOKEN_TTL_S, caller)
    stream.parameter(name="token", value=token)
    if caller:
        stream.parameter(name="caller", value=caller)
    response = VoiceResponse()
    response.append(connect)
    return str(response)


def draining_twiml(d: Deployment) -> str:
    """A new call while this instance drains for shutdown (D44): say so and hang up. Behind a
    load balancer few reach here: /healthz already answers 503."""
    response = VoiceResponse()
    response.say(f"Thanks for calling {d.customer.name}. We can't take your call right now. "
                 f"{CALL_BACK}")  # fmt: skip
    response.hangup()
    return str(response)


def transfer_twiml(settings: TwilioSettings, d: Deployment, line: str) -> str:
    response = VoiceResponse()
    response.say(line, language=d.agent.language)
    dial = Dial(
        timeout=DIAL_TIMEOUT_S,
        action=settings.public_url + DIAL_RESULT_PATH,
        method="POST",
    )
    dial.number(d.escalation.handoff_number)
    response.append(dial)
    return str(response)


def dial_result_twiml(d: Deployment, status: str) -> str:
    response = VoiceResponse()
    if status not in ("completed", "answered"):  # busy, no-answer, failed: don't just hang up
        response.say(f"{APOLOGY} {NO_ANSWER}", language=d.agent.language)
    response.hangup()
    return str(response)


def transfer_for(client: Any, settings: TwilioSettings, d: Deployment, call_sid: str) -> Transfer:
    """client: a twilio.rest.Client with an async HTTP client."""

    async def transfer(line: str) -> None:
        await client.calls(call_sid).update_async(twiml=transfer_twiml(settings, d, line))

    return transfer


async def signed_form(request: Request, settings: TwilioSettings) -> dict[str, str]:
    """The POST parameters, only if Twilio signed this request. 403 otherwise."""
    form = await request.form()
    # The URL Twilio called, not the one the proxy forwarded to us.
    url = settings.public_url + request.url.path
    if request.url.query:
        url += f"?{request.url.query}"
    signature = request.headers.get("x-twilio-signature", "")
    if not RequestValidator(settings.auth_token).validate(url, form, signature):
        logger.warning("rejected webhook: bad Twilio signature", path=request.url.path)
        raise HTTPException(status_code=403, detail="invalid signature")
    return {k: str(v) for k, v in form.items()}


async def api_verified_form(
    request: Request,
    settings: TwilioSettings,
    lookup: Callable[[str], Awaitable[Any]],
    accepted: dict[str, float],
    now: float,
) -> tuple[dict[str, str], str]:
    """Development only (D73): an unsigned /twilio/voice request, accepted only if the REST
    API, asked with our credentials, shows its CallSid as a live call on our account that
    is inbound to our number or placed from it through the API, created within
    UNSIGNED_MAX_AGE_S, and not accepted before. Returns the form and the caller number,
    taken from the API's record, never from the unsigned form. 403 otherwise."""
    form = {k: str(v) for k, v in (await request.form()).items()}
    call_sid = form.get("CallSid", "")
    for sid, at in list(accepted.items()):
        if now - at > 2 * UNSIGNED_MAX_AGE_S:
            del accepted[sid]
    reason = ""
    caller = ""
    if not CALL_SID.fullmatch(call_sid) or form.get("AccountSid") != settings.account_sid:
        reason = "not a call sid on this account"
    elif call_sid in accepted:
        reason = "call sid already accepted"
    else:
        try:
            call = await lookup(call_sid)
        except Exception as e:  # no answer from the API is no proof: reject
            reason = f"api lookup failed: {type(e).__name__}"
        else:
            # The SDK's CallInstance names the caller `_from` ("from" is a keyword).
            from_ = getattr(call, "_from", None)
            inbound = call.direction == "inbound" and call.to == settings.phone_number
            ours = call.direction == "outbound-api" and from_ == settings.phone_number
            created = call.date_created
            if call.account_sid != settings.account_sid or not (inbound or ours):
                reason = "the api shows no call to or from our number"
            elif call.status not in LIVE_CALL:
                reason = f"call is {call.status}"
            elif created is None or now - created.timestamp() > UNSIGNED_MAX_AGE_S:
                reason = f"call is older than {UNSIGNED_MAX_AGE_S} s"
            elif inbound:
                caller = caller_number(from_)
    if reason:
        logger.warning("rejected unsigned webhook", path=request.url.path, reason=reason)
        raise HTTPException(status_code=403, detail="invalid signature")
    accepted[call_sid] = now
    logger.warning(
        f"call accepted WITHOUT a Twilio signature ({UNSIGNED_DEV_FALLBACK}, development "
        "only): verified through the Twilio REST API instead",
        call_sid=call_sid,
    )
    return form, caller


async def read_start(websocket: WebSocket) -> dict[str, Any]:
    """Twilio sends `connected`, then `start` (which names the call), then audio."""
    for _ in range(3):
        message = json.loads(await websocket.receive_text())
        if message.get("event") == "start":
            start = message["start"]
            if not isinstance(start, dict):
                break
            return start
    raise ValueError("no start message")


def authorized_stream(start: dict[str, Any], settings: TwilioSettings, now: float) -> bool:
    call_sid = start.get("callSid")
    params = start.get("customParameters")
    if not isinstance(call_sid, str) or not isinstance(params, dict):
        return False
    return (
        start.get("accountSid") == settings.account_sid
        and isinstance(start.get("streamSid"), str)
        and valid_stream_token(
            settings.auth_token, call_sid, str(params.get("token", "")), now,
            caller_number(str(params.get("caller", ""))),
        )
    )  # fmt: skip


def media_transport(websocket: WebSocket, stream_sid: str) -> FastAPIWebsocketTransport:
    serializer = TwilioFrameSerializer(
        stream_sid=stream_sid,
        # Off on purpose: it hangs up through the REST API when the pipeline ends, which would
        # cut off a call we just transferred. Closing the stream ends an untransferred call,
        # because nothing follows <Connect> in our TwiML.
        params=TwilioFrameSerializer.InputParams(auto_hang_up=False),
    )
    return FastAPIWebsocketTransport(
        websocket,
        FastAPIWebsocketParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
            add_wav_header=False,
            serializer=serializer,
            allowed_origins=[],  # Twilio sends no Origin; the stream token authenticates
        ),
    )


def twilio_router(
    deployment: Deployment,
    settings: TwilioSettings,
    on_stream: Any,  # async (transport, call_sid, caller: str) -> None
    warm: Any = None,  # warm.WarmTransfers
    accepting: Any = lambda: True,  # () -> bool: False while draining for shutdown (D44)
    lookup_call: Callable[[str], Awaitable[Any]] | None = None,  # CallSid -> REST call (D73)
) -> APIRouter:
    router = APIRouter()
    accepted_unsigned: dict[str, float] = {}

    if warm is not None:
        from voice_runtime.warm import ACCEPT_PATH, CONFERENCE_PATH, STATUS_PATH

        @router.post(ACCEPT_PATH)
        async def warm_accept(request: Request) -> Response:
            form = await signed_form(request, settings)
            room = request.query_params.get("room", "")
            twiml = await warm.accept(room, form.get("Digits", ""))
            return Response(twiml, media_type="text/xml")

        @router.post(STATUS_PATH)
        async def warm_status(request: Request) -> Response:
            form = await signed_form(request, settings)
            room = request.query_params.get("room", "")
            await warm.staff_call_event(room, form.get("CallStatus", ""))
            return Response(status_code=204)

        @router.post(CONFERENCE_PATH)
        async def warm_conference(request: Request) -> Response:
            form = await signed_form(request, settings)
            await warm.conference_event(
                request.query_params.get("room", ""),
                form.get("StatusCallbackEvent", ""),
                form.get("CallSid", ""),
            )
            return Response(status_code=204)

    @router.post(VOICE_PATH)
    async def voice(request: Request) -> Response:
        if (
            settings.unsigned_dev_fallback
            and lookup_call is not None
            and "x-twilio-signature" not in request.headers
        ):
            form, caller = await api_verified_form(
                request, settings, lookup_call, accepted_unsigned, time.time()
            )
        else:
            form = await signed_form(request, settings)
            caller = caller_number(form.get("From"))
        call_sid = form.get("CallSid")
        if not call_sid:
            raise HTTPException(status_code=400, detail="CallSid missing")
        if not accepting():
            logger.warning("incoming call refused: draining", call_sid=call_sid)
            return Response(draining_twiml(deployment), media_type="text/xml")
        logger.info("incoming call", call_sid=call_sid)  # never log From: it's PHI
        return Response(voice_twiml(settings, call_sid, time.time(), caller), media_type="text/xml")

    @router.post(DIAL_RESULT_PATH)
    async def dial_result(request: Request) -> Response:
        form = await signed_form(request, settings)
        status = form.get("DialCallStatus", "")
        logger.info("transfer dial finished", call_sid=form.get("CallSid"), status=status)
        return Response(dial_result_twiml(deployment, status), media_type="text/xml")

    @router.websocket(STREAM_PATH)
    async def stream(websocket: WebSocket) -> None:
        await websocket.accept()
        try:
            start = await asyncio.wait_for(read_start(websocket), START_TIMEOUT_S)
        except WebSocketDisconnect:
            return
        except (TimeoutError, ValueError, KeyError, TypeError, AttributeError):
            start = {}
        if not authorized_stream(start, settings, time.time()):
            logger.warning("rejected media stream: no valid start message or token")
            await websocket.close(code=1008)
            return
        transport = media_transport(websocket, start["streamSid"])
        caller = caller_number(str(start["customParameters"].get("caller", "")))
        await finish_call(on_stream(transport, start["callSid"], caller))

    return router


async def finish_call(call: Awaitable[None]) -> None:
    """Runs one call to its end. A CancelledError the call lets out when this task was not
    cancelled (a pipeline task cancelled during teardown, after a transfer for instance) is
    the end of the call, not a failure of the request: it is logged and absorbed. A real
    cancellation of this task (server shutdown, the client gone) still propagates."""
    try:
        await call
    except asyncio.CancelledError:
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            raise
        logger.info("call ended by an internal cancellation")
