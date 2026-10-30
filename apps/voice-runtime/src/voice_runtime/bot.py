"""Talk to a deployment's agent from the browser (local WebRTC, no phone needed).

    uv run --env-file .env python -m voice_runtime.bot -t webrtc
    open http://localhost:7860/client

DEPLOYMENT picks the deployment.yaml (default: the clinic demo).
"""

import os
import uuid
from pathlib import Path

from loguru import logger
from pipecat.pipeline.runner import PipelineRunner
from pipecat.runner.types import RunnerArguments
from pipecat.runner.utils import create_transport
from pipecat.transports.base_transport import TransportParams
from prometheus_client import start_http_server

from voice_runtime.config import load_deployment
from voice_runtime.observability import (
    ACTIVE_CALLS,
    CALLS,
    METRICS_PORT,
    configure_logging,
)
from voice_runtime.pipeline import build_worker

DEFAULT_DEPLOYMENT = "deployments/clinic-demo/deployment.yaml"


async def bot(runner_args: RunnerArguments) -> None:
    # Here, not at import: the dev runner's main() replaces loguru's handlers on startup.
    configure_logging(os.environ.get("LOG_LEVEL", "INFO"))
    deployment = load_deployment(Path(os.environ.get("DEPLOYMENT", DEFAULT_DEPLOYMENT)))
    transport = await create_transport(
        runner_args,
        {"webrtc": lambda: TransportParams(audio_in_enabled=True, audio_out_enabled=True)},
    )
    call_id = uuid.uuid4().hex
    with logger.contextualize(call_id=call_id, deployment=deployment.customer.id):
        worker = build_worker(transport, deployment, os.environ)
        CALLS.labels(deployment.customer.id).inc()
        active = ACTIVE_CALLS.labels(deployment.customer.id)
        active.inc()
        logger.info("call started")
        try:
            await PipelineRunner(handle_sigint=runner_args.handle_sigint).run(worker)
        finally:
            active.dec()
            logger.info("call ended")


if __name__ == "__main__":
    import sys

    from pipecat.runner.run import main

    # The runner prints a box-drawing banner; Windows' cp1252 stdout can't encode it when piped.
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    start_http_server(METRICS_PORT)  # GET http://localhost:8000/metrics
    main()
