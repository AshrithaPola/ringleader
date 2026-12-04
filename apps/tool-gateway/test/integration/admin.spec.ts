/** The dashboard's read-only API (D30): its own token, redacted transcripts only. */
import { randomUUID } from "node:crypto";
import request from "supertest";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import { callOutcome } from "../../src/admin/admin.service.js";
import { type Fixture, setup, TOKEN } from "./fixture.js";

const ADMIN = "admin-integration-token-0123456789abcdef";
let f: Fixture;
let noAdmin: Fixture;
const callId = randomUUID();
const otherTenantCall = randomUUID();

const get = (path: string, token: string | null = ADMIN, app = f.app) => {
  const r = request(app.getHttpServer()).get(path);
  return token ? r.set("Authorization", `Bearer ${token}`) : r;
};

beforeAll(async () => {
  f = await setup((d) => d, [], { adminToken: ADMIN });
  noAdmin = await setup();
  const now = new Date();
  await f.db.query(
    "insert into calls (id, customer_id, channel, started_at, ended_at, trace_id) values ($1, $2, 'phone', $3, $4, $5)",
    [callId, f.customerId, new Date(now.getTime() - 95_000), now, "a".repeat(32)],
  );
  const turns: [string, string, boolean][] = [
    ["agent", "Thanks for calling, this is Ava.", true],
    ["caller", "My name is [NAME], born [DOB].", true],
    ["caller", "RAW UNREDACTED Jordan Testwell", false], // must never be returned
    ["agent", "Rule pass text", true],
  ];
  for (const [seq, [role, text, redacted]] of turns.entries()) {
    await f.db.query(
      `insert into transcript_turns (customer_id, call_id, seq, role, text, redacted, spoken_at)
       values ($1, $2, $3, $4, $5, $6, $7)`,
      [f.customerId, callId, seq, role, text, redacted, now],
    );
  }
  await f.db.query(
    `insert into redacted_transcripts (call_id, seq, customer_id, role, text, found, redactor, spoken_at)
     values ($1, 3, $2, 'agent', 'Both passes text', '{}', 'presidio-test', $3)`,
    [callId, f.customerId, now],
  );
  // A tool call through the real API, so the audit row is real.
  const verifiedCall = await (async () => {
    const res = await f.call(
      "verify_caller",
      { full_name: f.patients.jordan.name, date_of_birth: f.patients.jordan.dob },
      { callId },
    );
    return res.body.verified;
  })();
  expect(verifiedCall).toBe(true);
  await f.call("book_appointment", { slot_id: f.slots.tue10, idempotency_key: `k-${randomUUID()}` }, { callId });
  // A call under a tenant this gateway doesn't serve.
  await f.db.query(
    "insert into calls (id, customer_id, channel, started_at, ended_at) values ($1, 'someone-else', 'phone', $2, $2)",
    [otherTenantCall, now],
  );
});

afterAll(async () => {
  await f.db.query("delete from calls where id = any($1)", [[callId, otherTenantCall]]);
  await noAdmin.close();
  await f.close();
});

describe("auth", () => {
  it("is off without ADMIN_TOKEN", async () => {
    const res = await get("/admin/deployments", ADMIN, noAdmin.app);
    expect(res.status).toBe(404);
  });

  it("needs the admin token; a deployment token is not enough", async () => {
    expect((await get("/admin/calls", null)).status).toBe(401);
    expect((await get("/admin/calls", TOKEN)).status).toBe(401);
    expect((await get("/admin/calls", "wrong")).status).toBe(401);
  });

  it("the admin token can't call tools", async () => {
    const res = await f.call("search_open_slots", { date_from: "2030-03-05" }, { token: ADMIN });
    expect(res.status).toBe(401);
  });
});

describe("endpoint inventory (docs/SECURITY.md)", () => {
  // Every route the gateway serves. A new one fails here until its protection is decided and
  // added to SECURITY.md's endpoint table.
  const OPEN = ["GET /healthz", "GET /readyz"];
  const SERVICE_TOKEN = ["POST /tools/:name"];
  const ADMIN_TOKEN = [
    "GET /admin/deployments",
    "GET /admin/deployments/:id",
    "GET /admin/calls",
    "GET /admin/calls/:id",
    "GET /admin/approvals",
    "POST /admin/approvals/:id/:decision", // plus the person's operator token (D50)
  ];

  const routes = (): string[] => {
    const router = f.app.getHttpAdapter().getInstance().router as {
      stack: { route?: { path: string; methods: Record<string, boolean> } }[];
    };
    return router.stack
      .filter((l) => l.route)
      .flatMap((l) => Object.keys(l.route!.methods).map((m) => `${m.toUpperCase()} ${l.route!.path}`))
      .sort();
  };

  it("lists exactly the reviewed routes", () => {
    expect(routes()).toEqual([...OPEN, ...SERVICE_TOKEN, ...ADMIN_TOKEN].sort());
  });

  it("refuses every non-open route without a token", async () => {
    const id = randomUUID();
    for (const route of [...SERVICE_TOKEN, ...ADMIN_TOKEN]) {
      const [method, path = ""] = route.split(" ");
      const url = path.replace(":name", "verify_caller").replace(":decision", "approve").replace(/:id/g, id);
      const req = request(f.app.getHttpServer());
      const res = await (method === "GET" ? req.get(url) : req.post(url).send({}));
      expect([route, res.status]).toEqual([route, 401]);
    }
  });
});

describe("views", () => {
  it("lists deployments with their config summary", async () => {
    const res = await get("/admin/deployments");
    expect(res.status).toBe(200);
    expect(res.body).toHaveLength(1);
    expect(res.body[0]).toMatchObject({
      customer_id: f.customerId,
      persona: "Ava",
      flow: { kind: "yaml", start: "greet" },
    });
    expect(res.body[0].tools).toContain("book_appointment");
    const full = await get(`/admin/deployments/${f.customerId}`);
    expect(full.body.customer.id).toBe(f.customerId);
    expect((await get("/admin/deployments/nope")).status).toBe(404);
  });

  it("lists calls with an outcome, newest first", async () => {
    const res = await get(`/admin/calls?customer=${f.customerId}`);
    const call = res.body.find((c: { call_id: string }) => c.call_id === callId);
    expect(call).toMatchObject({ outcome: "booked", turns: 4, duration_s: 95, trace_id: "a".repeat(32) });
  });

  it("shows a call with only redacted transcript text", async () => {
    const res = await get(`/admin/calls/${callId}`);
    expect(res.status).toBe(200);
    const text = res.body.transcript.map((t: { text: string | null }) => t.text);
    expect(text).toEqual([
      "Thanks for calling, this is Ava.",
      "My name is [NAME], born [DOB].",
      null,
      "Both passes text",
    ]);
    expect(res.body.transcript.map((t: { redaction: string }) => t.redaction)).toEqual([
      "rules",
      "rules",
      "withheld",
      "rules+presidio",
    ]);
    expect(JSON.stringify(res.body)).not.toContain("RAW UNREDACTED");
    expect(JSON.stringify(res.body)).not.toContain("Testwell");
    expect(res.body.tool_calls.map((t: { tool: string }) => t.tool)).toEqual(["verify_caller", "book_appointment"]);
    expect(res.body.tool_calls[0].request).toEqual({ full_name: "[NAME]", date_of_birth: "[DOB]" });
  });

  it("doesn't show calls of tenants this gateway doesn't serve", async () => {
    expect((await get(`/admin/calls/${otherTenantCall}`)).status).toBe(404);
    const list = await get("/admin/calls");
    expect(list.body.map((c: { call_id: string }) => c.call_id)).not.toContain(otherTenantCall);
    expect((await get("/admin/calls/not-a-uuid")).status).toBe(400);
  });
});

describe("callOutcome", () => {
  it("names what the call achieved", () => {
    const transfer = { accepted: false, settled: false, caller_gone: false };
    expect(callOutcome([], [{ ...transfer, accepted: true, settled: true }])).toBe("transferred (warm)");
    expect(callOutcome([], [{ ...transfer, caller_gone: true }])).toBe("caller hung up on hold");
    expect(callOutcome([], [{ ...transfer, settled: true }])).toBe("transferred (cold fallback)");
    expect(callOutcome([{ tool: "create_ticket", outcome: "ok" }], [])).toBe("ticket created");
    expect(callOutcome([{ tool: "book_appointment", outcome: "slot_unavailable" }], [])).toBe("information only");
    expect(callOutcome([{ tool: "verify_caller", outcome: "ok" }], [])).toBe("verified, no change");
    expect(callOutcome([{ tool: "escalate_to_human", outcome: "ok" }], [])).toBe("escalated");
  });
});
