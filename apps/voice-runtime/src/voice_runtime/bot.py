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
from pipecat.pipeline.runner import PipelineRunner
from pipecat.runner.types import RunnerArguments
from pipecat.runner.utils import create_transport
from pipecat.transports.base_transport import TransportParams
from prometheus_client import start_http_server

from voice_runtime.config import Deployment, load_deployment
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
        worker = build_worker(transport, deployment, os.environ, transcript)
        CALLS.labels(deployment.customer.id).inc()
        active = ACTIVE_CALLS.labels(deployment.customer.id)
        active.inc()
        logger.info("call started")
        try:
            await PipelineRunner(handle_sigint=runner_args.handle_sigint).run(worker)
        finally:
            active.dec()
            logger.info("call ended", turns=len(transcript.turns))
            await _save(transcript, deployment)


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
    main()
