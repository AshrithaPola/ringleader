"""The voice runtime's web server.

    python -m voice_runtime.server              # phone calls through Twilio
    python -m voice_runtime.server --browser    # talk from your browser, no Twilio

Both serve /healthz (readiness: 503 while draining), /livez and /metrics. Real environment variables win over .env.
DEPLOYMENT picks the deployment.yaml (default: the clinic demo).
"""

import argparse
import asyncio
import os
import sys
import uuid
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from loguru import logger
from pipecat.transports.base_transport import BaseTransport
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from twilio.http.async_http_client import AsyncTwilioHttpClient
from twilio.rest import Client

from postcall_models.codec import CodecConfigError, codec_from_env
from voice_runtime.browser import add_browser_routes
from voice_runtime.config import Deployment, load_deployment
from voice_runtime.drain import DEFAULT_DRAIN_TIMEOUT_S, CallTracker, DrainingServer
from voice_runtime.gateway import GatewaySettings
from voice_runtime.knowledge import Embedder, local_embedder
from voice_runtime.observability import configure_logging
from voice_runtime.phone import (
    SAMPLE_RATE,
    SettingsError,
    TwilioSettings,
    transfer_for,
    twilio_router,
)
from voice_runtime.pipeline import LLM_KEYS, ServicesFactory, build_services
from voice_runtime.session import FallbackClip, run_call
from voice_runtime.tracing import setup_tracing
from voice_runtime.warm import PostgresWarmStore, WarmTransfers

DEFAULT_DEPLOYMENT = "deployments/clinic-demo/deployment.yaml"
DEFAULT_PORT = 8000  # infra/prometheus/prometheus.yml scrapes this port
PROVIDER_KEYS = ("DEEPGRAM_API_KEY",)  # plus each configured LLM's key (LLM_KEYS, D53)
TWILIO_KEYS = ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "PUBLIC_BASE_URL", "TWILIO_PHONE_NUMBER")
GATEWAY_KEYS = ("TOOL_GATEWAY_URL", "TOOL_GATEWAY_TOKEN")


def llm_keys(deployment: Deployment) -> list[str]:
    """The keys of the primary and fallback LLMs, once each (both on Groq: one key)."""
    p = deployment.providers
    keys = [LLM_KEYS.get(c.provider) for c in (p.llm, p.llm_fallback) if c]
    return list(dict.fromkeys(k for k in keys if k))


def required_settings(deployment: Deployment, *, browser: bool) -> list[str]:
    return [
        *PROVIDER_KEYS,
        *llm_keys(deployment),
        *(() if browser else TWILIO_KEYS),
        *(GATEWAY_KEYS if deployment.tools.enabled else ()),
    ]


def require(env: Mapping[str, str], names: list[str]) -> None:
    """One error naming every missing setting, so a fresh setup fails once, not five times."""
    missing = [k for k in names if not env.get(k, "").strip()]
    if missing:
        raise SettingsError(f"missing settings: {', '.join(missing)}")


def create_app(
    deployment: Deployment,
    env: Mapping[str, str],
    *,
    twilio: TwilioSettings | None = None,
    browser: bool = False,
    twilio_client: Any = None,
    services: ServicesFactory = build_services,
    clip: FallbackClip | None = None,
    gateway: GatewaySettings | None = None,
    embedder: Embedder | None = None,
    tracker: CallTracker | None = None,
) -> FastAPI:
    """twilio: serve phone calls. browser: serve the local WebRTC client.
    gateway: the tool gateway; without it the agent has no tools.
    embedder: for knowledge retrieval (default: the local model, loaded before serving).
    tracker: active calls and the draining state (D44); app.state.calls."""
    calls = tracker or CallTracker()
    clip = clip or FallbackClip(deployment, env)
    client = twilio_client
    webrtc = None
    dsn = env.get("DATABASE_URL", "").strip()
    store = PostgresWarmStore(dsn) if dsn else None  # memory otherwise (lost on restart)
    warm = WarmTransfers(client, twilio, deployment, store) if twilio else None
    if twilio and twilio.unsigned_dev_fallback:
        logger.warning(
            "TWILIO_UNSIGNED_DEV_FALLBACK is on (development only, D73): an unsigned "
            "/twilio/voice is accepted if the Twilio REST API confirms the call"
        )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        nonlocal client
        http = None
        if twilio and client is None:
            http = AsyncTwilioHttpClient(timeout=5)  # needs a running event loop
            client = Client(twilio.account_sid, twilio.auth_token, http_client=http)
        if warm:
            warm.client = client
        if embedder is None and "search_knowledge" in deployment.tools.enabled:
            # ~3 s once per process (and a one-time download): before serving, not on a call.
            await asyncio.to_thread(local_embedder)
        clip.get()  # start rendering, so the first caller has the clip too
        yield
        if webrtc:
            await webrtc.close()
        if http:
            await http.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.warm_transfers = warm  # transfers in flight (tests and future admin endpoints)
    app.state.calls = calls

    @app.middleware("http")
    async def refuse_new_calls(request: Request, call_next: Any) -> Any:
        """While draining (D44), a new browser session gets 503. (A new phone call is refused in
        the signed voice webhook. Media streams are websockets and never pass here: a call we
        already answered keeps its stream.)"""
        if not calls.accepting:
            path = request.url.path
            if browser and (path == "/start" or path.endswith("/api/offer")):
                return Response("draining", status_code=503)
        return await call_next(request)

    @app.get("/healthz")
    async def healthz() -> Response:
        status = "ok" if calls.accepting else "draining"
        body = {"status": status, "deployment": deployment.customer.id,
                "active_calls": calls.active}  # fmt: skip
        return JSONResponse(body, status_code=200 if calls.accepting else 503)

    @app.get("/livez")
    async def livez() -> dict[str, str]:
        """Liveness: the process answers. 200 while draining too, unlike /healthz (the
        readiness check), so an orchestrator never restarts a pod that is finishing calls."""
        return {"status": "alive"}

    @app.get("/metrics")
    async def metrics() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    if twilio:
        settings = twilio

        async def on_stream(transport: BaseTransport, call_sid: str, caller: str = "") -> None:
            call_id = str(uuid.uuid4())
            await run_call(
                transport,
                deployment,
                env,
                call_id=call_id,
                channel="phone",
                fallback_audio=clip.get(),
                transfer=transfer_for(client, settings, deployment, call_sid),
                warm_transfer=warm.for_call(call_sid, call_id) if warm else None,
                sample_rate=SAMPLE_RATE,
                services=services,
                gateway=gateway,
                embedder=embedder,
                caller_number=caller or None,
                tracker=calls,
            )

        app.include_router(
            twilio_router(
                deployment,
                settings,
                on_stream,
                warm,
                accepting=lambda: calls.accepting,
                lookup_call=lambda sid: client.calls(sid).fetch_async(),
            )
        )

    if browser:

        async def on_session(transport: BaseTransport) -> None:
            await run_call(
                transport,
                deployment,
                env,
                call_id=str(uuid.uuid4()),
                channel="webrtc",
                fallback_audio=clip.get(),
                services=services,
                gateway=gateway,
                embedder=embedder,
                tracker=calls,
            )

        webrtc = add_browser_routes(app, on_session)

    return app


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Ring Leader voice runtime")
    parser.add_argument("--browser", action="store_true", help="local WebRTC client, no Twilio")
    args = parser.parse_args(argv)

    load_dotenv(Path(".env"), override=False)  # never over a variable that is already set
    env = os.environ
    deployment = load_deployment(Path(env.get("DEPLOYMENT", DEFAULT_DEPLOYMENT)))
    try:
        require(env, required_settings(deployment, browser=args.browser))
        twilio = None if args.browser else TwilioSettings.from_env(env)
        gateway = GatewaySettings.from_env(env) if deployment.tools.enabled else None
        if env.get("TEMPORAL_ADDRESS", "").strip():
            codec_from_env(env)  # payloads are encrypted (D49): fail now, not at a call's end
    except (SettingsError, CodecConfigError) as e:
        sys.exit(f"voice-runtime: {e}. Set them in the environment or .env (see README).")
    configure_logging(env.get("LOG_LEVEL", "INFO"), env.get("LOKI_URL", "").strip() or None)
    setup_tracing(env)  # OTLP to OTEL_EXPORTER_OTLP_ENDPOINT if set (D27)
    app = create_app(deployment, env, twilio=twilio, browser=args.browser, gateway=gateway)
    # The browser routes have no authentication, so they never listen beyond this machine.
    host = "127.0.0.1" if args.browser else env.get("HOST", "127.0.0.1")
    port = int(env.get("PORT", DEFAULT_PORT))
    if args.browser:
        print(f"Open http://localhost:{port}/client", file=sys.stderr)
    drain_s = float(env.get("DRAIN_TIMEOUT_S", DEFAULT_DRAIN_TIMEOUT_S))
    config = uvicorn.Config(app, host=host, port=port, access_log=False, log_level="warning")
    # The first SIGTERM drains calls (up to drain_s) before uvicorn closes connections (D44).
    DrainingServer(config, app.state.calls, drain_s).run()


if __name__ == "__main__":
    main()
