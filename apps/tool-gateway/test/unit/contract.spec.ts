import { describe, expect, it } from "vitest";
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
});
