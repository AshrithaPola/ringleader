/** Staged rollout (D46): shadow routes writes to a person, assisted waits for an operator, full writes. */
import { randomUUID } from "node:crypto";
import request from "supertest";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import { type Fixture, setup, TOKEN } from "./fixture.js";

const ADMIN = "admin-rollout-token-0123456789abcdef0123";
const DANA = "operator-dana-token-0123456789abcdef0123";
const SAM = "operator-sam-token-0123456789abcdef01234";
const OPERATORS = [
  { name: "Dana at the front desk", token: DANA },
  { name: "Sam", token: SAM },
];
const key = () => `k-${randomUUID()}`;

let shadow: Fixture;
let assisted: Fixture;
let full: Fixture;

beforeAll(async () => {
  shadow = await setup((d) => ({ ...d, rollout_mode: "shadow" }), [], {
    adminToken: ADMIN,
    operators: OPERATORS,
  });
  assisted = await setup(
    (d) => ({ ...d, rollout_mode: "assisted", rollout_approval_timeout_s: 2 }),
    [],
    { adminToken: ADMIN, operators: OPERATORS },
  );
  full = await setup((d) => ({ ...d, rollout_mode: "full" }));
});

afterAll(async () => {
  await Promise.all([shadow?.close(), assisted?.close(), full?.close()]);
});

const admin = (f: Fixture) => ({
  list: (status = "open") =>
    request(f.app.getHttpServer())
      .get(`/admin/approvals?status=${status}`)
      .set("Authorization", `Bearer ${ADMIN}`),
  decide: (id: string, decision: string, body: object = {}, operator: string | null = SAM) => {
    const req = request(f.app.getHttpServer())
      .post(`/admin/approvals/${id}/${decision}`)
      .set("Authorization", `Bearer ${ADMIN}`);
    if (operator !== null) req.set("X-Operator-Token", operator);
    return req.send(body);
  },
});

async function rows(f: Fixture, callId: string) {
  const { rows } = await f.db.query(
    "select id, tool, mode, status, summary, outcome, decided_by, reason from pending_writes where call_id = $1 order by created_at",
    [callId],
  );
  return rows;
}

async function appointments(f: Fixture, callId: string) {
  const { rows } = await f.db.query(
    "select id, status from appointments where booked_call_id = $1 or cancelled_call_id = $1",
    [callId],
  );
  return rows;
}

/** Wait for the held write to show up as pending, as the dashboard would see it. */
async function pendingFor(f: Fixture, callId: string): Promise<string> {
  for (let i = 0; i < 100; i++) {
    const r = await rows(f, callId);
    if (r[0]?.status === "pending") return r[0].id as string;
    await new Promise((res) => setTimeout(res, 20));
  }
  throw new Error("no pending write appeared");
}

describe("shadow", () => {
  it("routes a booking to a person: 202, nothing booked, queued with a PHI-free summary", async () => {
    const callId = await shadow.verifiedCall("jordan");
    const body = { slot_id: shadow.slots.tue10, reason: "Jordan's knee hurts", idempotency_key: key() };
    const res = await shadow.call("book_appointment", body, { callId });
    expect(res.status).toBe(202);
    expect(res.body.error).toBe("routed_to_human");
    expect(res.body.message).toMatch(/not made/);
    expect(await appointments(shadow, callId)).toEqual([]);

    const [row] = await rows(shadow, callId);
    expect(row).toMatchObject({ tool: "book_appointment", mode: "shadow", status: "routed" });
    expect(row.summary.request).toEqual({
      slot_id: shadow.slots.tue10,
      reason: "[TEXT]",
      idempotency_key: body.idempotency_key,
    });
    expect(row.summary.preview).toMatchObject({ starts_at: "2030-03-05T10:00:00-05:00", provider_name: "Dr. Adaeze Okafor" });
    expect(JSON.stringify(row.summary)).not.toMatch(/knee|Jordan/);

    const { rows: audit } = await shadow.db.query(
      "select outcome, status_code from tool_audit_log where call_id = $1 and tool = 'book_appointment'",
      [callId],
    );
    expect(audit).toEqual([{ outcome: "routed_to_human", status_code: 202 }]);

    // The slot is still open, and a retry under the same key is the same answer, queued once.
    const search = await shadow.call("search_open_slots", { date_from: "2030-03-05" }, { callId });
    expect(search.status).toBe(200);
    expect(search.body.slots.map((s: { slot_id: string }) => s.slot_id)).toContain(shadow.slots.tue10);
    const again = await shadow.call("book_appointment", body, { callId });
    expect(again.status).toBe(202);
    expect(again.body).toEqual(res.body);
    expect(await rows(shadow, callId)).toHaveLength(1);
  });

  it("refuses a write that would fail at once, without queueing it", async () => {
    const callId = await shadow.verifiedCall("jordan");
    const res = await shadow.call(
      "book_appointment",
      { slot_id: shadow.slots.past, idempotency_key: key() },
      { callId },
    );
    expect(res.status).toBe(422);
    expect(res.body.error).toBe("slot_in_past");
    expect(await rows(shadow, callId)).toEqual([]);
  });

  it("refuses a staged write without an idempotency key, and neither queues nor books it", async () => {
    for (const f of [shadow, assisted]) {
      const callId = await f.verifiedCall("jordan");
      const res = await f.call("book_appointment", { slot_id: f.slots.tue10 }, { callId });
      expect([res.status, res.body.error]).toEqual([400, "invalid_request"]);
      expect(await rows(f, callId)).toEqual([]);
      expect(await appointments(f, callId)).toEqual([]);
    }
  });

  it("still requires verification before any write", async () => {
    const res = await shadow.call("book_appointment", { slot_id: shadow.slots.tue10, idempotency_key: key() });
    expect(res.status).toBe(403);
    expect(res.body.error).toBe("verification_required");
  });

  it("lets the dashboard mark a routed write done, and not approve it", async () => {
    const callId = await shadow.verifiedCall("priya");
    await shadow.call("book_appointment", { slot_id: shadow.slots.tue11, idempotency_key: key() }, { callId });
    const [row] = await rows(shadow, callId);
    const open = await admin(shadow).list();
    expect(open.status).toBe(200);
    const listed = open.body.find((r: { id: string }) => r.id === row.id);
    expect(listed).toMatchObject({ status: "routed", mode: "shadow" });
    expect(listed).not.toHaveProperty("request"); // the stored request never leaves

    expect((await admin(shadow).decide(row.id, "approve")).status).toBe(400);
    // decided_by is whoever's operator token it was; a "by" in the body is ignored (D50).
    const done = await admin(shadow).decide(row.id, "done", { by: "someone else" }, DANA);
    expect(done.status).toBe(200);
    expect(done.body).toMatchObject({ status: "done", decided_by: "Dana at the front desk" });
    expect((await admin(shadow).list()).body.map((r: { id: string }) => r.id)).not.toContain(row.id);
    expect((await admin(shadow).list("all")).body.map((r: { id: string }) => r.id)).toContain(row.id);
  });

  it("guards the decision routes like the rest of the admin API", async () => {
    const res = await request(shadow.app.getHttpServer())
      .post(`/admin/approvals/${randomUUID()}/done`)
      .set("Authorization", "Bearer not-the-admin-token");
    expect(res.status).toBe(401);
    expect((await admin(shadow).decide(randomUUID(), "done")).status).toBe(404);
    expect((await admin(shadow).decide(randomUUID(), "delete")).status).toBe(404);
  });

  it("needs a person's operator token to decide, not just the admin token (D50)", async () => {
    const callId = await shadow.verifiedCall("priya");
    await shadow.call("book_appointment", { slot_id: shadow.slots.tue11, idempotency_key: key() }, { callId });
    const [row] = await rows(shadow, callId);
    const none = await admin(shadow).decide(row.id, "done", {}, null);
    expect(none.status).toBe(401);
    expect(none.body.error).toBe("unauthorized");
    expect((await admin(shadow).decide(row.id, "done", {}, ADMIN)).status).toBe(401);
    expect((await admin(shadow).decide(row.id, "done", {}, `${SAM}x`)).status).toBe(401);
    expect((await rows(shadow, callId))[0]).toMatchObject({ status: "routed", decided_by: null });
    // An operator token without the admin token gets nowhere either.
    const noAdmin = await request(shadow.app.getHttpServer())
      .post(`/admin/approvals/${row.id}/done`)
      .set("X-Operator-Token", SAM);
    expect(noAdmin.status).toBe(401);
  });

  it("turns decisions off when no operators are set up", async () => {
    const plain = await setup((d) => ({ ...d, rollout_mode: "shadow" }), [], { adminToken: ADMIN });
    try {
      const callId = await plain.verifiedCall("priya");
      await plain.call("book_appointment", { slot_id: plain.slots.tue11, idempotency_key: key() }, { callId });
      const [row] = await rows(plain, callId);
      expect((await admin(plain).list()).status).toBe(200); // reading still works
      const res = await admin(plain).decide(row.id, "done");
      expect(res.status).toBe(404);
      expect(res.body.message).toContain("OPERATOR_TOKENS");
    } finally {
      await plain.close();
    }
  });
});

describe("assisted", () => {
  it("stops holding when the caller hangs up, so a later approval writes nothing (D50)", async () => {
    const callId = await assisted.verifiedCall("jordan");
    const body = { slot_id: assisted.slots.tue10, idempotency_key: key() };
    // The runtime's tool call is cancelled when the call ends: its request closes early.
    const hungUp = request(assisted.app.getHttpServer())
      .post("/tools/book_appointment")
      .set("X-Call-Id", callId)
      .set("Authorization", `Bearer ${TOKEN}`)
      .timeout(400)
      .send(body)
      .then(
        () => "answered",
        (e: { timeout?: number }) => (e.timeout ? "aborted" : "error"),
      );
    const id = await pendingFor(assisted, callId);
    expect(await hungUp).toBe("aborted");
    for (let i = 0; i < 50 && (await rows(assisted, callId))[0]?.status === "pending"; i++) {
      await new Promise((r) => setTimeout(r, 20));
    }
    expect((await rows(assisted, callId))[0]).toMatchObject({ status: "expired", decided_by: "caller_gone" });
    expect((await admin(assisted).decide(id, "approve", {}, DANA)).status).toBe(400); // too late
    expect(await appointments(assisted, callId)).toEqual([]);
  });

  it("holds the write until an operator approves, then makes it", async () => {
    const callId = await assisted.verifiedCall("jordan");
    const body = { slot_id: assisted.slots.tue10, idempotency_key: key() };
    const pending = assisted.call("book_appointment", body, { callId }).then((r) => r);
    const id = await pendingFor(assisted, callId);
    expect(await appointments(assisted, callId)).toEqual([]); // nothing yet, while the caller holds
    const ok = await admin(assisted).decide(id, "approve", {}, DANA);
    expect(ok.status).toBe(200);

    const res = await pending;
    expect(res.status).toBe(200);
    expect(res.body.appointment.starts_at).toBe("2030-03-05T10:00:00-05:00");
    expect(await appointments(assisted, callId)).toEqual([
      { id: res.body.appointment.appointment_id, status: "booked" },
    ]);
    expect((await rows(assisted, callId))[0]).toMatchObject({ status: "approved", outcome: "ok", decided_by: "Dana at the front desk" });

    // A retry under the same key replays the booking: no second hold, no second booking.
    const again = await assisted.call("book_appointment", body, { callId });
    expect(again.status).toBe(200);
    expect(again.body).toEqual(res.body);
    expect(await rows(assisted, callId)).toHaveLength(1);
  });

  it("makes nothing when the operator rejects", async () => {
    const callId = await assisted.verifiedCall("priya");
    const pending = assisted
      .call("book_appointment", { slot_id: assisted.slots.tue1030, idempotency_key: key() }, { callId })
      .then((r) => r);
    const id = await pendingFor(assisted, callId);
    const no = await admin(assisted).decide(id, "reject", { reason: "Dr. Okafor is out that day" });
    expect(no.status).toBe(200);
    const res = await pending;
    expect(res.status).toBe(409);
    expect(res.body.error).toBe("write_rejected");
    expect(await appointments(assisted, callId)).toEqual([]);
    expect((await rows(assisted, callId))[0]).toMatchObject({ status: "rejected", reason: "Dr. Okafor is out that day" });
    expect((await admin(assisted).decide(id, "approve")).status).toBe(400); // decided once
  });

  it("expires the write when no one decides in time", async () => {
    const callId = await assisted.verifiedCall("jordan");
    const started = Date.now();
    const res = await assisted.call(
      "book_appointment",
      { slot_id: assisted.slots.tue11, idempotency_key: key() },
      { callId },
    );
    expect(Date.now() - started).toBeGreaterThanOrEqual(1900);
    expect(res.status).toBe(408);
    expect(res.body.error).toBe("approval_timeout");
    expect(await appointments(assisted, callId)).toEqual([]);
    const [row] = await rows(assisted, callId);
    expect(row).toMatchObject({ status: "expired", decided_by: "timeout" });
    expect((await admin(assisted).decide(row.id, "approve")).status).toBe(400); // too late
  });

  it("reports the slot gone when it was taken while the caller held", async () => {
    const slot = await assisted.addSlot("2030-03-07T09:00");
    const callId = await assisted.verifiedCall("jordan");
    const pending = assisted
      .call("book_appointment", { slot_id: slot, idempotency_key: key() }, { callId })
      .then((r) => r);
    const id = await pendingFor(assisted, callId);
    // Someone else books it at the desk meanwhile.
    await assisted.db.query(
      `insert into appointments (customer_id, patient_id, slot_id, status, booked_via)
       values ($1, $2, $3, 'booked', 'front_desk')`,
      [assisted.customerId, assisted.patients.priya.id, slot],
    );
    await admin(assisted).decide(id, "approve");
    const res = await pending;
    expect(res.status).toBe(409);
    expect(res.body.error).toBe("slot_unavailable");
    expect((await rows(assisted, callId))[0]).toMatchObject({ status: "approved", outcome: "slot_unavailable" });
  });

  it("doesn't hold reads", async () => {
    const callId = await assisted.verifiedCall("jordan");
    const res = await assisted.call("find_patient_appointments", {}, { callId });
    expect(res.status).toBe(200);
    expect(await rows(assisted, callId)).toEqual([]);
  });
});

describe("full", () => {
  it("writes at once and queues nothing", async () => {
    const callId = await full.verifiedCall("jordan");
    const res = await full.call(
      "book_appointment",
      { slot_id: full.slots.tue10, idempotency_key: key() },
      { callId },
    );
    expect(res.status).toBe(200);
    expect(await appointments(full, callId)).toHaveLength(1);
    expect(await rows(full, callId)).toEqual([]);
  });
});
