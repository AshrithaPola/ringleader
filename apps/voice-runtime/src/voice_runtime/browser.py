"""Talk to the agent from a browser over local WebRTC: no phone, no Twilio.

Serves Pipecat's prebuilt client at /client and the signalling it needs. These routes are
unauthenticated, so the server only enables them in --browser mode, bound to localhost.
"""

import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import APIRouter, BackgroundTasks, FastAPI, Request
from fastapi.responses import RedirectResponse
from pipecat.transports.base_transport import BaseTransport, TransportParams
from pipecat.transports.smallwebrtc.connection import SmallWebRTCConnection
from pipecat.transports.smallwebrtc.request_handler import (
    IceCandidate,
    SmallWebRTCPatchRequest,
    SmallWebRTCRequest,
    SmallWebRTCRequestHandler,
)
from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport
from pipecat_ai_prebuilt.frontend import PipecatPrebuiltUI


def add_browser_routes(
    app: FastAPI, on_session: Callable[[BaseTransport], Awaitable[None]]
) -> SmallWebRTCRequestHandler:
    handler = SmallWebRTCRequestHandler(host="localhost")
    router = APIRouter()

    async def connected(connection: SmallWebRTCConnection, tasks: BackgroundTasks) -> None:
        transport = SmallWebRTCTransport(
            webrtc_connection=connection,
            params=TransportParams(audio_in_enabled=True, audio_out_enabled=True),
        )
        tasks.add_task(on_session, transport)

    @router.get("/status")
    async def status() -> dict[str, Any]:
        return {"status": "ready", "transports": ["webrtc"]}

    @router.post("/start")
    async def start() -> dict[str, str]:
        return {"sessionId": str(uuid.uuid4())}

    @router.post("/api/offer")
    @router.post("/sessions/{session_id}/api/offer")
    async def offer(request: Request, tasks: BackgroundTasks) -> Any:
        return await handler.handle_web_request(
            request=SmallWebRTCRequest.from_dict(await request.json()),
            webrtc_connection_callback=lambda connection: connected(connection, tasks),
        )

    @router.patch("/api/offer")
    @router.patch("/sessions/{session_id}/api/offer")
    async def ice_candidates(request: Request) -> dict[str, str]:
        body = await request.json()
        await handler.handle_patch_request(
            SmallWebRTCPatchRequest(
                pc_id=body["pc_id"],
                candidates=[IceCandidate(**c) for c in body.get("candidates", [])],
            )
        )
        return {"status": "success"}

    @router.get("/", include_in_schema=False)
    async def root() -> RedirectResponse:
        return RedirectResponse(url="/client/")

    app.include_router(router)
    app.mount("/client", PipecatPrebuiltUI)
    return handler
