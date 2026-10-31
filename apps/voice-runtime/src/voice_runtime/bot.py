"""Talk to a deployment's agent from the browser (local WebRTC, no phone needed).

    uv run --env-file .env python -m voice_runtime.bot -t webrtc
    open http://localhost:7860/client

DEPLOYMENT picks the deployment.yaml (default: the clinic demo).
"""

import asyncio
import os
import uuid
from pathlib import Path

from loguru import logger
from pipecat.runner.types import RunnerArguments
from pipecat.runner.utils import create_transport
from pipecat.transports.base_transport import TransportParams
from pipecat.workers.runner import WorkerRunner
from prometheus_client import start_http_server

from voice_runtime.config import Deployment, load_deployment
from voice_runtime.failures import fallback_message, render_fallback_audio
from voice_runtime.observability import (
    ACTIVE_CALLS,
    CALLS,
    ERRORS,
    METRICS_PORT,
    configure_logging,
)
from voice_runtime.pipeline import build_worker
from voice_runtime.transcripts import Transcript, save_transcript

DEFAULT_DEPLOYMENT = "deployments/clinic-demo/deployment.yaml"


async def bot(runner_args: RunnerArguments) -> None:
    # Here, not at import: the dev runner's main() replaces loguru's handlers on startup.
    configure_logging(os.environ.get("LOG_LEVEL", "INFO"))
    deployment = load_deployment(Path(os.environ.get("DEPLOYMENT", DEFAULT_DEPLOYMENT)))
    transport = await create_transport(
        runner_args,
        {"webrtc": lambda: TransportParams(audio_in_enabled=True, audio_out_enabled=True)},
    )
    call_id = str(uuid.uuid4())
    transcript = Transcript(call_id, deployment.customer.id, channel="webrtc")
    with logger.contextualize(call_id=call_id, deployment=deployment.customer.id):
        audio = await _fallback_audio(deployment)
        worker = build_worker(transport, deployment, os.environ, transcript, audio)
        CALLS.labels(deployment.customer.id).inc()
        active = ACTIVE_CALLS.labels(deployment.customer.id)
        active.inc()
        logger.info("call started")
        try:
            runner = WorkerRunner(handle_sigint=runner_args.handle_sigint)
            await runner.add_workers(worker)
            await runner.run()
        finally:
            active.dec()
            logger.info("call ended", turns=len(transcript.turns))
            await _save(transcript, deployment)


RENDER_TIMEOUT_S = 15  # off the call path, so generous; a render takes ~2 s
_fallback_cache: dict[tuple[str, str], bytes] = {}
_renders: set[asyncio.Task[None]] = set()


async def _render(d: Deployment) -> None:
    key = (d.providers.tts.voice_id, fallback_message(d))
    audio = await render_fallback_audio(d, os.environ["DEEPGRAM_API_KEY"], RENDER_TIMEOUT_S)
    if audio:
        _fallback_cache[key] = audio


async def _fallback_audio(d: Deployment) -> bytes | None:
    """Never waits: a call without the clip only loses the apology if TTS itself fails."""
    key = (d.providers.tts.voice_id, fallback_message(d))
    if key not in _fallback_cache and not _renders:
        task = asyncio.create_task(_render(d))  # ready for the next call
        _renders.add(task)
        task.add_done_callback(_renders.discard)
    return _fallback_cache.get(key)


async def _save(transcript: Transcript, deployment: Deployment) -> None:
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        logger.warning("DATABASE_URL not set; transcript not saved")
        return
    try:
        await asyncio.to_thread(save_transcript, dsn, transcript, deployment.pii_redaction)
        logger.info("transcript saved", turns=len(transcript.turns))
    except Exception:  # the call is over; a lost transcript must not crash the runner
        ERRORS.labels(deployment.customer.id, "transcript_store").inc()
        logger.exception("transcript save failed")


if __name__ == "__main__":
    import sys

    from pipecat.runner.run import main

    # The runner prints a box-drawing banner; Windows' cp1252 stdout can't encode it when piped.
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    start_http_server(METRICS_PORT)  # GET http://localhost:8000/metrics
    # Warm the fallback clip before taking calls, so the first caller has it too.
    asyncio.run(_render(load_deployment(Path(os.environ.get("DEPLOYMENT", DEFAULT_DEPLOYMENT)))))
    main()
