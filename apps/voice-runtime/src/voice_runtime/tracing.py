"""OpenTelemetry for the voice runtime (D27): one trace per call.

    call (session.py)
     ├─ conversation, turn, llm, tts      Pipecat's own spans (PipelineWorker enable_tracing)
     ├─ stt                               per caller turn, from Flux's StartOfTurn to EndOfTurn
     ├─ flow.node <name>                  each conversation-graph node, while it's current
     ├─ tool <name>                       each gateway call; traceparent continues it there
     └─ transfer.warm / transfer.cold     handing the call to a person

Exported over OTLP/HTTP when OTEL_EXPORTER_OTLP_ENDPOINT is set (e.g. Tempo); otherwise the
global provider is OpenTelemetry's no-op and spans cost nothing. Span attributes are ids,
names and outcomes, never what the caller said.
"""

from collections.abc import Mapping

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor, SpanExporter

TRACER = "ringleader.voice_runtime"
_installed = False


def setup_tracing(env: Mapping[str, str], exporter: SpanExporter | None = None) -> bool:
    """Install the SDK provider once. `exporter` is for tests (exports synchronously)."""
    global _installed
    if _installed:
        return True
    endpoint = env.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
    if exporter is None and not endpoint:
        return False
    provider = TracerProvider(
        resource=Resource.create({"service.name": env.get("OTEL_SERVICE_NAME", "voice-runtime")})
    )
    if exporter is not None:
        provider.add_span_processor(SimpleSpanProcessor(exporter))
    else:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        url = endpoint.rstrip("/") + "/v1/traces"
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=url)))
    trace.set_tracer_provider(provider)
    _installed = True
    return True


def tracer() -> trace.Tracer:
    return trace.get_tracer(TRACER)


def current_ids() -> dict[str, str]:
    """trace_id/span_id of the active span, for log lines; empty outside a span."""
    ctx = trace.get_current_span().get_span_context()
    if not ctx.is_valid:
        return {}
    return {"trace_id": format(ctx.trace_id, "032x"), "span_id": format(ctx.span_id, "016x")}
