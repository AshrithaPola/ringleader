/**
 * JSON log lines with the current trace id (D27), to stdout and, when LOKI_URL is set, pushed
 * to Loki in small batches. Log messages never contain request values (see tools.service.ts).
 */
import type { LoggerService } from "@nestjs/common";
import { currentTraceId } from "./tracing.js";

type Level = "error" | "warn" | "info" | "debug";

/** A message with the trace it belongs to, when no span is active yet (see requestTraceId). */
export interface Traced {
  msg: string;
  trace_id?: string;
}

const isTraced = (m: unknown): m is Traced =>
  typeof m === "object" && m !== null && typeof (m as Traced).msg === "string";

export class JsonLogger implements LoggerService {
  private buffer: [string, string][] = [];
  private timer: NodeJS.Timeout | null = null;

  constructor(
    private readonly lokiUrl = process.env.LOKI_URL?.trim(),
    private readonly service = process.env.OTEL_SERVICE_NAME ?? "tool-gateway",
  ) {}

  log(message: unknown, context?: string) {
    this.write("info", message, context);
  }
  error(message: unknown, _trace?: string, context?: string) {
    this.write("error", message, context);
  }
  warn(message: unknown, context?: string) {
    this.write("warn", message, context);
  }
  debug(message: unknown, context?: string) {
    this.write("debug", message, context);
  }

  line(level: Level, message: unknown, context?: string): Record<string, unknown> {
    const traceId = currentTraceId() ?? (isTraced(message) ? message.trace_id : undefined);
    return {
      ts: new Date().toISOString(),
      level: level.toUpperCase(),
      logger: context ?? "nest",
      msg: isTraced(message) ? message.msg : String(message),
      service: this.service,
      ...(traceId ? { trace_id: traceId } : {}),
    };
  }

  private write(level: Level, message: unknown, context?: string) {
    const json = JSON.stringify(this.line(level, message, context));
    process.stdout.write(`${json}\n`);
    if (this.lokiUrl) {
      this.buffer.push([`${BigInt(Date.now()) * 1_000_000n}`, json]);
      this.timer ??= setTimeout(() => void this.flush(), 1000);
    }
  }

  async flush(): Promise<void> {
    this.timer = null;
    const values = this.buffer.splice(0);
    if (!values.length || !this.lokiUrl) return;
    try {
      await fetch(`${this.lokiUrl.replace(/\/$/, "")}/loki/api/v1/push`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ streams: [{ stream: { service: this.service }, values }] }),
      });
    } catch {
      // Logs must never take the gateway down; stdout still has them.
    }
  }
}
