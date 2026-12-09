/**
 * OpenTelemetry for the gateway (D27). One span per tool call, continuing the caller's trace
 * from the `traceparent` header the voice runtime sends, so a call is one trace across both
 * services. Exported over OTLP/HTTP when OTEL_EXPORTER_OTLP_ENDPOINT is set; otherwise spans
 * are no-ops. Tests install an in-memory exporter instead.
 */
import {
  context,
  type Context,
  propagation,
  type Span,
  SpanKind,
  SpanStatusCode,
  trace,
} from "@opentelemetry/api";
import { AsyncLocalStorageContextManager } from "@opentelemetry/context-async-hooks";
import { W3CTraceContextPropagator } from "@opentelemetry/core";
import { OTLPTraceExporter } from "@opentelemetry/exporter-trace-otlp-http";
import { resourceFromAttributes } from "@opentelemetry/resources";
import {
  BatchSpanProcessor,
  type SpanExporter,
  SimpleSpanProcessor,
  TracerProvider,
} from "@opentelemetry/sdk-trace";

const SERVICE = "tool-gateway";
let installed: TracerProvider | null = null;

/** Install tracing. `exporter` is for tests (spans exported synchronously). */
export function setupTracing(env: NodeJS.ProcessEnv, exporter?: SpanExporter): boolean {
  if (installed) return true;
  const endpoint = env.OTEL_EXPORTER_OTLP_ENDPOINT?.trim();
  if (!exporter && !endpoint) return false;
  const processor = exporter
    ? new SimpleSpanProcessor({ exporter })
    : new BatchSpanProcessor({
        exporter: new OTLPTraceExporter({ url: `${endpoint!.replace(/\/$/, "")}/v1/traces` }),
      });
  installed = new TracerProvider({
    resource: resourceFromAttributes({ "service.name": env.OTEL_SERVICE_NAME ?? SERVICE }),
    spanProcessors: [processor],
  });
  context.setGlobalContextManager(new AsyncLocalStorageContextManager().enable());
  propagation.setGlobalPropagator(new W3CTraceContextPropagator());
  trace.setGlobalTracerProvider(installed);
  return true;
}

export async function shutdownTracing(): Promise<void> {
  await installed?.shutdown();
}

/** The trace context a request carries (W3C traceparent), or the current one. */
export function contextFrom(headers: Record<string, unknown>): Context {
  return propagation.extract(context.active(), headers);
}

/** Run `fn` inside a server span for one tool call. */
export async function withToolSpan<T>(
  parent: Context,
  tool: string,
  attributes: Record<string, string>,
  fn: (span: Span) => Promise<T>,
): Promise<T> {
  const tracer = trace.getTracer(SERVICE);
  return tracer.startActiveSpan(
    `tool ${tool}`,
    { kind: SpanKind.SERVER, attributes: { "tool.name": tool, ...attributes } },
    parent,
    async (span) => {
      try {
        return await fn(span);
      } catch (e) {
        span.setStatus({ code: SpanStatusCode.ERROR });
        throw e;
      } finally {
        span.end();
      }
    },
  );
}

const TRACEPARENT = /^[\da-f]{2}-([\da-f]{32})-[\da-f]{16}-[\da-f]{2}$/;

/**
 * The trace id a request's W3C `traceparent` header names, or undefined. For log lines written
 * before the tool span exists (an auth refusal), and when tracing isn't exported at all: the line
 * still names the caller's trace, so Grafana can link it (D65).
 */
export function requestTraceId(headers: Record<string, unknown>): string | undefined {
  const header = headers.traceparent;
  const m = typeof header === "string" ? TRACEPARENT.exec(header.trim().toLowerCase()) : null;
  return m && !/^0+$/.test(m[1]!) ? m[1] : undefined;
}

/** The current trace id, for log lines. */
export function currentTraceId(): string | undefined {
  const span = trace.getActiveSpan();
  const id = span?.spanContext().traceId;
  return id && !/^0+$/.test(id) ? id : undefined;
}

export { SpanStatusCode };
