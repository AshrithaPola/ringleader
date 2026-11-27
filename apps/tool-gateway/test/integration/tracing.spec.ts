/** One trace per call across services (D27): the gateway continues the runtime's trace. */
import { randomUUID } from "node:crypto";
import { InMemorySpanExporter } from "@opentelemetry/sdk-trace";
import { afterAll, beforeAll, beforeEach, expect, it } from "vitest";
import { setupTracing } from "../../src/tracing.js";
import { type Fixture, setup } from "./fixture.js";

const exporter = new InMemorySpanExporter();
let f: Fixture;

beforeAll(async () => {
  setupTracing({}, exporter); // before the app, like main.ts
  f = await setup();
});
afterAll(async () => {
  await f.close();
});
beforeEach(() => exporter.reset());

const TRACE = "4bf92f3577b34da6a3ce929d0e0e4736";
const PARENT = "00f067aa0ba902b7";

it("continues the caller's trace from traceparent, one span per tool call", async () => {
  const callId = randomUUID();
  const res = await f
    .call("search_open_slots", { date_from: "2030-03-05" }, { callId })
    .set("traceparent", `00-${TRACE}-${PARENT}-01`);
  expect(res.status).toBe(200);
  const [span] = exporter.getFinishedSpans();
  expect(span!.name).toBe("tool search_open_slots");
  expect(span!.spanContext().traceId).toBe(TRACE);
  expect(span!.parentSpanContext?.spanId).toBe(PARENT);
  expect(span!.attributes).toMatchObject({
    "tool.name": "search_open_slots",
    "tool.outcome": "ok",
    "customer.id": f.customerId,
    "call.id": callId,
    "http.response.status_code": 200,
  });
});

it("records refusals as outcomes, without values", async () => {
  await f
    .call("book_appointment", { slot_id: "Jordan Testwell", idempotency_key: "k".repeat(10) })
    .set("traceparent", `00-${TRACE}-${PARENT}-01`);
  const [span] = exporter.getFinishedSpans();
  expect(span!.attributes["tool.outcome"]).toBe("invalid_request");
  expect(JSON.stringify(span!.attributes)).not.toContain("Testwell");
});

it("starts a new trace when the caller sends none", async () => {
  await f.call("search_open_slots", { date_from: "2030-03-05" });
  const [span] = exporter.getFinishedSpans();
  expect(span!.parentSpanContext).toBeUndefined();
  expect(span!.spanContext().traceId).not.toBe(TRACE);
});
