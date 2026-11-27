import { randomUUID } from "node:crypto";
import { afterAll, beforeAll, expect, it } from "vitest";
import { type Fixture, setup } from "./fixture.js";

let f: Fixture;
beforeAll(async () => {
  // A deployment that turns search_open_slots off and gates it behind verification.
  f = await setup((d) => ({
    ...d,
    tools: { enabled: d.tools.enabled.filter((t) => t !== "escalate_to_human") },
    verification: {
      ...d.verification,
      required_for_tools: [...d.verification.required_for_tools, "search_open_slots"],
    },
  }));
});
afterAll(async () => {
  await f.close();
});

it("refuses a tool the deployment doesn't enable, and audits it", async () => {
  const callId = randomUUID();
  const res = await f.call("escalate_to_human", { reason: "other" }, { callId });
  expect(res.status).toBe(404);
  expect(res.body.error).toBe("tool_not_enabled");
  const { rows } = await f.db.query("select outcome from tool_audit_log where call_id = $1", [callId]);
  expect(rows).toEqual([{ outcome: "tool_not_enabled" }]);
});

it("lets config add verification to a tool the code leaves open", async () => {
  const res = await f.call("search_open_slots", { date_from: "2030-03-05" });
  expect(res.status).toBe(403);
  const callId = await f.verifiedCall("jordan");
  expect((await f.call("search_open_slots", { date_from: "2030-03-05" }, { callId })).status).toBe(200);
});
