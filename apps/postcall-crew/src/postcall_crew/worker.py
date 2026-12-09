"""The crew's Temporal worker (D34, D37): runs the workflow's run_crew step, nothing else.

    make crew-worker   # the deployment's model; needs GROQ_API_KEY (or ANTHROPIC_API_KEY for Claude)
    POSTCALL_CREW_LLM=fake make crew-worker   # the fake LLM: free, keyless, for local runs

Its own process and environment because CrewAI pins pydantic and openai below the platform's.
Settings: TEMPORAL_ADDRESS (default localhost:7233), TEMPORAL_NAMESPACE, CREW_METRICS_PORT
(default 9465), OTEL_EXPORTER_OTLP_ENDPOINT (traces), LOKI_URL (logs, with each line's
trace_id, D65), TEMPORAL_PAYLOAD_KEY (required: payloads are encrypted, D49).
"""

import asyncio
import os
import sys
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor

from crewai.llms.base_llm import BaseLLM
from temporalio import activity
from temporalio.client import Client
from temporalio.contrib.opentelemetry import TracingInterceptor
from temporalio.runtime import PrometheusConfig, Runtime, TelemetryConfig
from temporalio.worker import Worker

from postcall_crew.crew import run
from postcall_crew.llms import FakeLLM, production_llm
from postcall_models import CREW_ACTIVITY, CREW_TASK_QUEUE, CrewInput, CrewResult
from postcall_models.codec import CodecConfigError, encrypted_data_converter
from postcall_models.loki import configure_stdlib_logging

SERVICE = "postcall-crew"


def llm_for(inp: CrewInput, env: Mapping[str, str]) -> BaseLLM:
    if env.get("POSTCALL_CREW_LLM") == "fake":
        return FakeLLM()
    return production_llm(inp.llm_model, inp.max_output_tokens)


@activity.defn(name=CREW_ACTIVITY)
def run_crew(inp: CrewInput) -> CrewResult:
    """A fresh LLM per call, so its usage counters are this call's alone."""
    return run(inp, llm_for(inp, os.environ))


def setup_tracing(env: Mapping[str, str]) -> None:
    endpoint = env.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
    if not endpoint:
        return
    from opentelemetry import trace
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    provider = TracerProvider(resource=Resource.create({"service.name": SERVICE}))
    url = endpoint.rstrip("/") + "/v1/traces"
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=url)))
    trace.set_tracer_provider(provider)


def worker(client: Client, pool: ThreadPoolExecutor) -> Worker:
    return Worker(
        client,
        task_queue=CREW_TASK_QUEUE,
        activities=[run_crew],
        activity_executor=pool,
        max_concurrent_activities=4,
    )


async def main(env: Mapping[str, str]) -> None:
    try:
        converter = encrypted_data_converter(env)  # payloads are encrypted (D49)
    except CodecConfigError as e:
        sys.exit(f"crew worker: {e}")
    # JSON lines with the trace id, to Loki too (D65). INFO: CrewAI's DEBUG holds prompts.
    configure_stdlib_logging(SERVICE, env.get("LOG_LEVEL", "INFO"),
                             env.get("LOKI_URL", "").strip() or None)  # fmt: skip
    setup_tracing(env)
    port = env.get("CREW_METRICS_PORT", "9465")
    rt = Runtime(
        telemetry=TelemetryConfig(metrics=PrometheusConfig(bind_address=f"0.0.0.0:{port}"))
    )
    client = await Client.connect(
        env.get("TEMPORAL_ADDRESS") or "localhost:7233",
        namespace=env.get("TEMPORAL_NAMESPACE") or "default",
        data_converter=converter,
        interceptors=[TracingInterceptor()],
        runtime=rt,
    )
    with ThreadPoolExecutor(max_workers=4) as pool:
        await worker(client, pool).run()


if __name__ == "__main__":
    asyncio.run(main(os.environ))
