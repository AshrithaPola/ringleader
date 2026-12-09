import { describe, expect, it, vi } from "vitest";
import { CATALOG, TOOL_NAMES, validatorFor } from "../../src/contract.js";
import { redactRequest } from "../../src/redact.js";
import { requestHash } from "../../src/tools/handlers.js";

describe("contract", () => {
  it("has a catalog entry for every tool, with booking changes always gated", () => {
    expect(Object.keys(CATALOG).sort()).toEqual([...TOOL_NAMES].sort());
    for (const [name, entry] of Object.entries(CATALOG)) {
      if (entry.changes_records) expect(entry.requires_verified_caller, name).toBe(true);
    }
  });

  it("validates requests and fills defaults", () => {
    const search = validatorFor("SearchOpenSlotsRequest");
    const body: Record<string, unknown> = { date_from: "2030-03-05" };
    expect(search(body)).toBe(true);
    expect(body.limit).toBe(5);
    expect(search({ date_from: "March 5th" })).toBe(false);
    expect(search({ date_from: "2030-03-05", extra: 1 })).toBe(false);
    const book = validatorFor("BookAppointmentRequest");
    expect(book({ slot_id: "not-a-uuid", idempotency_key: "k".repeat(8) })).toBe(false);
    expect(book({ slot_id: crypto.randomUUID(), idempotency_key: "short" })).toBe(false);
  });
});

describe("redactRequest", () => {
  it("replaces PHI fields with their placeholders", () => {
    expect(
      redactRequest("VerifyCallerRequest", { full_name: "Jordan Testwell", date_of_birth: "1980-01-02" }),
    ).toEqual({ full_name: "[NAME]", date_of_birth: "[DOB]" });
    const id = crypto.randomUUID();
    expect(
      redactRequest("BookAppointmentRequest", {
        slot_id: id,
        reason: "chest pain since Tuesday",
        idempotency_key: "call:tool-1",
      }),
    ).toEqual({ slot_id: id, reason: "[TEXT]", idempotency_key: "call:tool-1" });
  });

  it("keeps only valid non-PHI values and drops unknown fields", () => {
    const out = redactRequest("BookAppointmentRequest", {
      slot_id: "Jordan Testwell 1980-01-02", // PHI typed into the wrong field
      patient_name: "Jordan Testwell",
      idempotency_key: "ok-key-123",
    });
    expect(out).toEqual({ slot_id: "[INVALID]", idempotency_key: "ok-key-123", _unknown_fields: 1 });
    expect(JSON.stringify(out)).not.toContain("Testwell");
    expect(redactRequest("BookAppointmentRequest", "Jordan")).toEqual({ _invalid_body: true });
    expect(redactRequest("BookAppointmentRequest", ["x"])).toEqual({ _invalid_body: true });
  });
});

describe("requestHash", () => {
  it("ignores the key and key order, but not the values or the tool", () => {
    const a = requestHash("book_appointment", { slot_id: "s", idempotency_key: "1", reason: "r" });
    expect(requestHash("book_appointment", { reason: "r", slot_id: "s", idempotency_key: "2" })).toBe(a);
    expect(requestHash("book_appointment", { slot_id: "t", idempotency_key: "1", reason: "r" })).not.toBe(a);
    expect(requestHash("cancel_appointment", { slot_id: "s", reason: "r" })).not.toBe(a);
  });
});

describe("JsonLogger", () => {
  it("adds the active trace id to log lines", async () => {
    const { JsonLogger } = await import("../../src/logging.js");
    const { trace, context, ROOT_CONTEXT } = await import("@opentelemetry/api");
    const { AsyncLocalStorageContextManager } = await import("@opentelemetry/context-async-hooks");
    context.setGlobalContextManager(new AsyncLocalStorageContextManager().enable());
    const logger = new JsonLogger(undefined, "tool-gateway");
    expect(logger.line("info", "no span").trace_id).toBeUndefined();
    const span = trace.wrapSpanContext({
      traceId: "4bf92f3577b34da6a3ce929d0e0e4736",
      spanId: "00f067aa0ba902b7",
      traceFlags: 1,
    });
    const line = context.with(trace.setSpan(ROOT_CONTEXT, span), () => logger.line("warn", "x", "auth"));
    expect(line.trace_id).toBe("4bf92f3577b34da6a3ce929d0e0e4736");
    expect(line).toMatchObject({ level: "WARN", logger: "auth", msg: "x", service: "tool-gateway" });
  });

  it("takes the trace a message names when no span is active (D65)", async () => {
    const { JsonLogger } = await import("../../src/logging.js");
    const logger = new JsonLogger(undefined, "tool-gateway");
    const line = logger.line("warn", { msg: "rejected", trace_id: "4bf92f3577b34da6a3ce929d0e0e4736" }, "auth");
    expect(line).toMatchObject({ msg: "rejected", trace_id: "4bf92f3577b34da6a3ce929d0e0e4736" });
    expect(logger.line("warn", { msg: "no trace" }).trace_id).toBeUndefined();
  });

  it("pushes to Loki labelled by service, with each line's JSON (D65)", async () => {
    const { JsonLogger } = await import("../../src/logging.js");
    const sent: { url: string; body: string }[] = [];
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockImplementation(async (url, init) => {
      sent.push({ url: String(url), body: String(init?.body) });
      return new Response(null, { status: 204 });
    });
    const write = vi.spyOn(process.stdout, "write").mockImplementation(() => true);
    try {
      const logger = new JsonLogger("http://loki:3100/", "tool-gateway");
      logger.warn({ msg: "rejected", trace_id: "4bf92f3577b34da6a3ce929d0e0e4736" }, "auth");
      await logger.flush();
    } finally {
      write.mockRestore();
      fetchSpy.mockRestore();
    }
    expect(sent).toHaveLength(1);
    expect(sent[0]!.url).toBe("http://loki:3100/loki/api/v1/push");
    const [stream] = JSON.parse(sent[0]!.body).streams;
    expect(stream.stream).toEqual({ service: "tool-gateway" });
    expect(JSON.parse(stream.values[0][1])).toMatchObject({ msg: "rejected", trace_id: "4bf92f3577b34da6a3ce929d0e0e4736" });
  });
});

describe("requestTraceId", () => {
  it("reads the trace id from a W3C traceparent header, or nothing", async () => {
    const { requestTraceId } = await import("../../src/tracing.js");
    const id = "4bf92f3577b34da6a3ce929d0e0e4736";
    expect(requestTraceId({ traceparent: `00-${id}-00f067aa0ba902b7-01` })).toBe(id);
    expect(requestTraceId({ traceparent: `00-${id.toUpperCase()}-00f067aa0ba902b7-01` })).toBe(id);
    expect(requestTraceId({ traceparent: `00-${"0".repeat(32)}-00f067aa0ba902b7-01` })).toBeUndefined();
    expect(requestTraceId({ traceparent: "garbage" })).toBeUndefined();
    expect(requestTraceId({})).toBeUndefined();
  });
});
