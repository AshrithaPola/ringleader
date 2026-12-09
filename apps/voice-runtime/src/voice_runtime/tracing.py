"""OpenTelemetry for the voice runtime (D27): one trace per call.

    call (session.py)
     ├─ conversation, turn, llm, tts      Pipecat's own spans (PipelineWorker enable_tracing)
     ├─ stt                               per caller turn, from Flux's StartOfTurn to EndOfTurn
     ├─ flow.node <name>                  each conversation-graph node, while it's current
     ├─ tool <name>                       each gateway call; traceparent continues it there
 ├─ prefetch                          the caller-number lookup at call start, beside the greeting (D41)
 ├─ knowledge.retrieve                each search_knowledge: knowledge.embed + the tool span (D40)
 ├─ guardrail.check                   each clause checked before speech; its duration is the check (D39)
     └─ transfer.warm / transfer.cold     handing the call to a person

Exported over OTLP/HTTP when OTEL_EXPORTER_OTLP_ENDPOINT is set (e.g. Tempo); otherwise the
global provider is OpenTelemetry's no-op and spans cost nothing.

No PHI leaves the process in a span. Our attributes are ids, names and outcomes; Pipecat's own
spans record prompts, LLM output, TTS text and STT transcripts, so DropContent strips every
content-bearing attribute (and event detail, and status descriptions) from every span before
it is exported, whoever created it.
"""

import re
from collections.abc import Mapping

from opentelemetry import context as otel_context
from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import Event, ReadableSpan, Span, SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor, SpanExporter
from opentelemetry.trace import Status

# Attribute keys that can carry what was said: Pipecat sets input, output, text, text_output,
# transcript and gen_ai.system_instructions; the rest are common GenAI conventions.
CONTENT_KEY = re.compile(
    r"(^|\.)(input|output|text|text_output|transcript|messages?|prompt|completion|content"
    r"|arguments|result)$|instruction",
    re.I,
)


def scrub(span: ReadableSpan) -> ReadableSpan:
    """A copy of the span without content: attributes, event details, status message."""
    attributes = {k: v for k, v in (span.attributes or {}).items() if not CONTENT_KEY.search(k)}
    events = [
        Event(e.name, {k: v for k, v in (e.attributes or {}).items() if k == "exception.type"},
              e.timestamp)
        for e in span.events
    ]  # fmt: skip
    return ReadableSpan(
        name=span.name,
        context=span.context,
        parent=span.parent,
        resource=span.resource,
        attributes=attributes,
        events=events,
        links=span.links,
        kind=span.kind,
        status=Status(span.status.status_code),  # error descriptions can quote content
        start_time=span.start_time,
        end_time=span.end_time,
        instrumentation_scope=span.instrumentation_scope,
    )


class DropContent(SpanProcessor):
    """Wraps the exporting processor so only scrubbed spans reach it."""

    def __init__(self, inner: SpanProcessor) -> None:
        self._inner = inner

    def on_start(self, span: Span, parent_context: otel_context.Context | None = None) -> None:
        self._inner.on_start(span, parent_context)

    def on_end(self, span: ReadableSpan) -> None:
        self._inner.on_end(scrub(span))

    def shutdown(self) -> None:
        self._inner.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self._inner.force_flush(timeout_millis)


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
        provider.add_span_processor(DropContent(SimpleSpanProcessor(exporter)))
    else:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        url = endpoint.rstrip("/") + "/v1/traces"
        provider.add_span_processor(DropContent(BatchSpanProcessor(OTLPSpanExporter(endpoint=url))))
    trace.set_tracer_provider(provider)
    _installed = True
    return True


def flush_tracing(timeout_ms: int = 5000) -> None:
    """Export what the batch processor still holds (a short-lived process, e.g. the live evals)."""
    provider = trace.get_tracer_provider()
    if isinstance(provider, TracerProvider):
        provider.force_flush(timeout_ms)


def tracer() -> trace.Tracer:
    return trace.get_tracer(TRACER)


def current_ids() -> dict[str, str]:
    """trace_id/span_id of the active span, for log lines; empty outside a span."""
    ctx = trace.get_current_span().get_span_context()
    if not ctx.is_valid:
        return {}
    return {"trace_id": format(ctx.trace_id, "032x"), "span_id": format(ctx.span_id, "016x")}
