"""Run one call, whatever carries its audio, and save its transcript when it ends."""

import asyncio
import os
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Literal

from loguru import logger
from pipecat.frames.frames import EndFrame, TTSSpeakFrame
from pipecat.transports.base_transport import BaseTransport
from pipecat.workers.runner import WorkerRunner

from postcall_models import CallEnded
from voice_runtime.config import Deployment
from voice_runtime.drain import CallTracker
from voice_runtime.failures import Transfer, fallback_message, render_fallback_audio
from voice_runtime.flows import BaseFlow, WarmTransfer, flow_for
from voice_runtime.gateway import GatewayClient, GatewaySettings, hold_seconds
from voice_runtime.knowledge import Embedder
from voice_runtime.observability import ACTIVE_CALLS, CALLS, ERRORS
from voice_runtime.pipeline import ServicesFactory, build_services, build_worker
from voice_runtime.postcall import CallEvents, call_events
from voice_runtime.redaction import redactor_for
from voice_runtime.tracing import current_ids, tracer
from voice_runtime.transcripts import Transcript, Turn, save_transcript

RENDER_TIMEOUT_S = 15  # off the call path, so generous; a render takes ~2 s


class FallbackClip:
    """The apology rendered ahead of time, for when TTS itself fails (D16)."""

    def __init__(self, deployment: Deployment, env: Mapping[str, str]) -> None:
        self._deployment, self._env = deployment, env
        self.audio: bytes | None = None
        self._render_task: asyncio.Task[None] | None = None

    def get(self) -> bytes | None:
        """Never waits: a call without the clip only loses the apology if TTS itself fails."""
        if self.audio is None and (self._render_task is None or self._render_task.done()):
            self._render_task = asyncio.create_task(self._render())  # ready for the next call
        return self.audio

    async def _render(self) -> None:
        self.audio = await render_fallback_audio(
            self._deployment, self._env["DEEPGRAM_API_KEY"], RENDER_TIMEOUT_S
        )
        if self.audio:
            logger.info("fallback audio ready", text=fallback_message(self._deployment))


async def run_call(
    transport: BaseTransport,
    deployment: Deployment,
    env: Mapping[str, str],
    *,
    call_id: str,
    channel: Literal["webrtc", "phone"],
    fallback_audio: bytes | None = None,
    transfer: Transfer | None = None,
    sample_rate: int | None = None,
    services: ServicesFactory = build_services,
    gateway: GatewaySettings | None = None,
    gateway_client: GatewayClient | None = None,
    warm_transfer: WarmTransfer | None = None,
    events: CallEvents | None = None,
    embedder: Embedder | None = None,
    caller_number: str | None = None,
    tracker: CallTracker | None = None,
) -> None:
    """tracker: this process's calls, for draining on shutdown (D44).
    events: where the call-ended event goes (default: Temporal if TEMPORAL_ADDRESS is set).
    gateway: the tool gateway to use (a client is made per call); gateway_client: a ready one.
    caller_number: the calling number (phone only), for the context prefetch (D41)."""
    transcript = Transcript(call_id, deployment.customer.id, channel=channel)
    client = gateway_client or (
        GatewayClient(
            gateway, call_id, deployment_id=deployment.customer.id, hold_s=hold_seconds(deployment)
        )
        if gateway
        else None
    )

    async def transfer_and_record(line: str) -> None:
        assert transfer
        await transfer(line)
        # Spoken by the phone provider, not our TTS, so the aggregators never see it.
        transcript.turns.append(Turn("agent", line, datetime.now(UTC)))

    span_attributes = {
        "call.id": call_id,
        "customer.id": deployment.customer.id,
        "call.channel": channel,
    }
    flow: BaseFlow | None = None
    with (
        tracer().start_as_current_span("call", attributes=span_attributes),
        logger.contextualize(call_id=call_id, deployment=deployment.customer.id),
    ):
        transcript.trace_id = current_ids().get("trace_id")
        # Built inside the call span, so its node spans are children of it.
        flow = (
            flow_for(
                deployment,
                client,
                transfer=transfer_and_record if transfer else None,
                warm_transfer=warm_transfer,
                embedder=embedder,
            )
            if client
            else None
        )
        worker = build_worker(
            transport,
            deployment,
            env,
            transcript,
            fallback_audio,
            transfer=transfer_and_record if transfer else None,
            sample_rate=sample_rate,
            services=services,
            call_id=call_id,
            flow=flow,
            caller_number=caller_number,
        )
        CALLS.labels(deployment.customer.id).inc()
        active = ACTIVE_CALLS.labels(deployment.customer.id)
        active.inc()
        logger.info("call started", channel=channel)

        async def stop(line: str) -> None:  # the drain limit: say why, then end the call
            await worker.queue_frames([TTSSpeakFrame(line), EndFrame()])

        try:
            runner = WorkerRunner(handle_sigint=False)  # the web server owns signals
            await runner.add_workers(worker)
            if tracker:
                async with tracker.track(call_id, stop):
                    await runner.run()
            else:
                await runner.run()
        finally:
            active.dec()
            if client and not gateway_client:
                await client.aclose()
            if flow:
                flow.close()
            logger.info("call ended", turns=len(transcript.turns))
            if await _save(transcript, deployment):
                # Still inside the call span: the post-call spans join this call's trace.
                await _post_call(transcript, deployment, events or call_events(env))


async def _save(transcript: Transcript, deployment: Deployment) -> bool:
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        logger.warning("DATABASE_URL not set; transcript not saved")
        return False
    try:
        await asyncio.to_thread(save_transcript, dsn, transcript, redactor_for(deployment))
        logger.info("transcript saved", turns=len(transcript.turns))
        return True
    except Exception as e:  # the call is over; a lost transcript must not crash the server
        ERRORS.labels(deployment.customer.id, "transcript_store").inc()
        # Type only: a database error message can quote the row it rejected.
        logger.error("transcript save failed", error=type(e).__name__)
        return False


async def _post_call(transcript: Transcript, deployment: Deployment, events: CallEvents) -> None:
    """The call-ended event (D37). Only after the save: the workflow reads the saved call."""
    ev = CallEnded(
        call_id=transcript.call_id,
        customer_id=deployment.customer.id,
        trace_id=transcript.trace_id,
    )
    try:
        await events.call_ended(ev)
    except Exception as e:  # Temporal down: the call is saved; a backfill can start it later
        ERRORS.labels(deployment.customer.id, "postcall_trigger").inc()
        logger.error("post-call workflow not started", error=type(e).__name__)
