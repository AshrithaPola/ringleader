"""The post-call worker (D37): runs PostCallWorkflow and every step but the crew's.

    make worker        # = uv run --package postcall --extra large-model --env-file .env python -m postcall.worker

The crew's step runs in its own worker (`make crew-worker`, D34), on its own task queue. Both
must be running for a workflow to finish; until then Temporal holds it, so nothing is lost.

Settings: TEMPORAL_ADDRESS (default localhost:7233), TEMPORAL_NAMESPACE (default), DATABASE_URL,
POSTCALL_METRICS_PORT (default 9464: workflow and activity counts for Prometheus),
OTEL_EXPORTER_OTLP_ENDPOINT (traces; the steps join each call's trace), LOKI_URL (logs, with
each line's trace_id, D65), TEMPORAL_PAYLOAD_KEY (required: payloads are encrypted, D49; see
postcall_models.codec).
"""

import asyncio
import os
import sys
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor

from loguru import logger
from temporalio.client import Client
from temporalio.contrib.opentelemetry import TracingInterceptor
from temporalio.runtime import PrometheusConfig, Runtime, TelemetryConfig
from temporalio.worker import Worker

from postcall.activities import PostCallActivities
from postcall.workflow import PostCallWorkflow
from postcall_models import TASK_QUEUE
from postcall_models.codec import CodecConfigError, encrypted_data_converter
from voice_runtime.observability import configure_logging
from voice_runtime.tracing import setup_tracing

SERVICE = "postcall-worker"


def runtime(env: Mapping[str, str]) -> Runtime:
    port = env.get("POSTCALL_METRICS_PORT", "9464")
    return Runtime(
        telemetry=TelemetryConfig(metrics=PrometheusConfig(bind_address=f"0.0.0.0:{port}"))
    )


async def connect(env: Mapping[str, str], rt: Runtime | None = None) -> Client:
    return await Client.connect(
        env.get("TEMPORAL_ADDRESS") or "localhost:7233",
        namespace=env.get("TEMPORAL_NAMESPACE") or "default",
        data_converter=encrypted_data_converter(env),
        interceptors=[TracingInterceptor()],
        runtime=rt,
    )


def worker(client: Client, activities: PostCallActivities, pool: ThreadPoolExecutor) -> Worker:
    return Worker(
        client,
        task_queue=TASK_QUEUE,
        workflows=[PostCallWorkflow],
        activities=activities.all(),
        activity_executor=pool,
        max_concurrent_activities=4,  # spaCy's large model is ~1 GB per loaded deployment
    )


async def main(env: Mapping[str, str]) -> None:
    dsn = env.get("DATABASE_URL")
    if not dsn:
        sys.exit("postcall worker: DATABASE_URL is not set")
    try:
        encrypted_data_converter(env)
    except CodecConfigError as e:
        sys.exit(f"postcall worker: {e}")
    # JSON lines with the trace id, to Loki too; Temporal's SDK logs through `logging` (D65).
    configure_logging(env.get("LOG_LEVEL", "INFO"), env.get("LOKI_URL", "").strip() or None,
                      SERVICE, stdlib=True)  # fmt: skip
    setup_tracing({**env, "OTEL_SERVICE_NAME": env.get("OTEL_SERVICE_NAME") or SERVICE})
    client = await connect(env, runtime(env))
    with ThreadPoolExecutor(max_workers=4) as pool:
        logger.info("post-call worker running", task_queue=TASK_QUEUE)
        await worker(client, PostCallActivities(dsn, env), pool).run()


if __name__ == "__main__":
    asyncio.run(main(os.environ))
