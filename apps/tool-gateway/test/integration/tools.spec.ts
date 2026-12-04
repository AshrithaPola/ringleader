import { randomUUID } from "node:crypto";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import { POOL } from "../../src/tokens.js";
import { type Fixture, setup } from "./fixture.js";

let f: Fixture;
beforeAll(async () => {
  f = await setup();
});
afterAll(async () => {
  await f.close();
});

const key = () => `test:${randomUUID()}`;
const bookings = async (slotId: string) =>
  (
    await f.db.query("select patient_id, status from appointments where slot_id = $1", [slotId])
  ).rows;
const auditRows = async (callId: string) =>
  (
    await f.db.query(
      "select tool, request, outcome, status_code, replayed, patient_id, appointment_id from tool_audit_log where call_id = $1 order by created_at, id",
      [callId],
    )
  ).rows;

describe("service auth", () => {
  it("rejects a missing or wrong token with the contract's error body", async () => {
    const none = await f.call("search_open_slots", { date_from: "2030-03-05" }, { token: null });
    expect(none.status).toBe(401);
    expect(none.body).toEqual({ error: "unauthorized", message: expect.any(String) });
    const wrong = await f.call("search_open_slots", { date_from: "2030-03-05" }, { token: "x" });
    expect(wrong.status).toBe(401);
  });

  it("leaves /healthz open", async () => {
    const { default: request } = await import("supertest");
    const res = await request(f.app.getHttpServer()).get("/healthz");
    expect(res.body).toEqual({ status: "ok", deployments: [f.customerId] });
  });

  it("answers /readyz while the database does, and 503 when it doesn't", async () => {
    const { default: request } = await import("supertest");
    const ok = await request(f.app.getHttpServer()).get("/readyz");
    expect([ok.status, ok.body.status]).toEqual([200, "ready"]);
    const pool = f.app.get(POOL) as { query: (sql: string) => Promise<unknown> };
    const real = pool.query.bind(pool);
    pool.query = async () => {
      throw new Error("connection refused");
    };
    try {
      const down = await request(f.app.getHttpServer()).get("/readyz");
      expect([down.status, down.body.status]).toEqual([503, "unavailable"]);
    } finally {
      pool.query = real;
    }
  });
});

describe("request checks", () => {
  it("404s an unknown tool without auditing it", async () => {
    const callId = randomUUID();
    const res = await f.call("delete_everything", {}, { callId });
    expect(res.status).toBe(404);
    expect(res.body.error).toBe("tool_not_enabled");
    expect(await auditRows(callId)).toEqual([]);
  });

  it("requires a UUID call id", async () => {
    const res = await f.call("search_open_slots", { date_from: "2030-03-05" }, { callId: "abc" });
    expect(res.status).toBe(400);
  });

  it("rejects an invalid body and audits it without the values", async () => {
    const callId = randomUUID();
    const res = await f.call(
      "book_appointment",
      { slot_id: "Jordan Testwell 1980-01-02", idempotency_key: key() },
      { callId },
    );
    expect(res.status).toBe(400);
    expect(res.body).toMatchObject({ error: "invalid_request", message: expect.stringContaining("/slot_id") });
    expect(JSON.stringify(res.body)).not.toContain("Testwell");
    const [row] = await auditRows(callId);
    expect(row).toMatchObject({ tool: "book_appointment", outcome: "invalid_request", status_code: 400 });
    expect(row.request.slot_id).toBe("[INVALID]");
  });

  it("returns ToolError for malformed JSON", async () => {
    const { default: request } = await import("supertest");
    const res = await request(f.app.getHttpServer())
      .post("/tools/search_open_slots")
      .set("Authorization", "Bearer integration-test-token-0123456789abcdef")
      .set("X-Call-Id", randomUUID())
      .set("Content-Type", "application/json")
      .send("{not json");
    expect(res.status).toBe(400);
    expect(res.body.error).toBe("invalid_request");
  });
});

describe("verify_caller", () => {
  it("verifies on name + DOB, ignoring case and punctuation", async () => {
    const callId = randomUUID();
    const res = await f.call(
      "verify_caller",
      { full_name: "  JORDAN   testwell ", date_of_birth: "1980-01-02" },
      { callId },
    );
    expect(res.body).toEqual({ verified: true, attempts_remaining: 2, subject_ref: expect.stringMatching(/^[0-9a-f]{16}$/) });
    const [row] = await auditRows(callId);
    expect(row.patient_id).toBe(f.patients.jordan.id);
  });

  it("counts failures and locks the call after max_attempts", async () => {
    const callId = randomUUID();
    const wrong = { full_name: "Jordan Testwell", date_of_birth: "1980-01-03" };
    expect((await f.call("verify_caller", wrong, { callId })).body).toEqual({
      verified: false,
      attempts_remaining: 1,
    });
    expect((await f.call("verify_caller", wrong, { callId })).body).toEqual({
      verified: false,
      attempts_remaining: 0,
    });
    const right = { full_name: "Jordan Testwell", date_of_birth: "1980-01-02" };
    const locked = await f.call("verify_caller", right, { callId });
    expect(locked.status).toBe(403);
    expect(locked.body.error).toBe("verification_locked");
  });

  describe("one verified person per call (D43)", () => {
    const jordan = { full_name: "Jordan Testwell", date_of_birth: "1980-01-02" };
    const priya = { full_name: "Priya Sampleton", date_of_birth: "1975-05-06" };
    const session = async (callId: string) =>
      (await f.db.query("select verified_patient_id, verification_attempts from call_sessions where call_id = $1", [callId])).rows[0];

    it("verifying as someone else after verifying is refused, and the call stays with the first", async () => {
      const callId = randomUUID();
      expect((await f.call("verify_caller", jordan, { callId })).body.verified).toBe(true);
      const other = await f.call("verify_caller", priya, { callId });
      expect(other.status).toBe(409);
      expect(other.body.error).toBe("already_verified");
      expect(await session(callId)).toEqual({ verified_patient_id: f.patients.jordan.id, verification_attempts: 0 });
      const appts = await f.call("find_patient_appointments", {}, { callId });
      expect(appts.status).toBe(200);
    });

    it("a deliberate miss doesn't clear the verification to make room for someone else", async () => {
      const callId = randomUUID();
      await f.call("verify_caller", jordan, { callId });
      const miss = await f.call("verify_caller", { ...priya, date_of_birth: "1900-01-01" }, { callId });
      expect(miss.body.error).toBe("already_verified");
      expect((await f.call("verify_caller", priya, { callId })).body.error).toBe("already_verified");
      expect((await session(callId)).verified_patient_id).toBe(f.patients.jordan.id);
    });

    it("verifying again as the same person is fine", async () => {
      const callId = randomUUID();
      const first = await f.call("verify_caller", jordan, { callId });
      const again = await f.call("verify_caller", jordan, { callId });
      expect(again.body).toEqual(first.body);
    });
  });

  it("never guesses between two patients with the same name and birthday", async () => {
    const res = await f.call("verify_caller", { full_name: "Sam Mockridge", date_of_birth: "1990-03-05" });
    expect(res.body.verified).toBe(false);
  });

  it("needs a first and last name", async () => {
    const res = await f.call("verify_caller", { full_name: "Testwell", date_of_birth: "1980-01-02" });
    expect(res.body.verified).toBe(false);
  });

  it("stores only placeholders in the audit log", async () => {
    const callId = randomUUID();
    await f.call("verify_caller", { full_name: "Priya Sampleton", date_of_birth: "1975-05-06" }, { callId });
    const [row] = await auditRows(callId);
    expect(row.request).toEqual({ full_name: "[NAME]", date_of_birth: "[DOB]" });
    const all = await f.db.query("select request::text as r from tool_audit_log where customer_id = $1", [
      f.customerId,
    ]);
    const text = all.rows.map((r) => r.r).join("\n");
    for (const value of ["Priya", "Sampleton", "1975-05-06", "Testwell", "1980-01-02"]) {
      expect(text).not.toContain(value);
    }
  });
});

describe("unverified callers", () => {
  it.each([
    ["find_patient_appointments", () => ({})],
    ["book_appointment", () => ({ slot_id: f.slots.tue11, idempotency_key: key() })],
    ["reschedule_appointment", () => ({ appointment_id: randomUUID(), new_slot_id: f.slots.tue11, idempotency_key: key() })],
    ["cancel_appointment", () => ({ appointment_id: randomUUID(), idempotency_key: key() })],
  ])("are refused %s, and nothing is written", async (tool, body) => {
    const callId = randomUUID();
    const res = await f.call(tool, body(), { callId });
    expect(res.status).toBe(403);
    expect(res.body.error).toBe("verification_required");
    expect(await bookings(f.slots.tue11)).toEqual([]);
    const [row] = await auditRows(callId);
    expect(row).toMatchObject({ tool, outcome: "verification_required", status_code: 403 });
  });

  it("are refused after a failed verification too", async () => {
    const callId = randomUUID();
    await f.call("verify_caller", { full_name: "Jordan Testwell", date_of_birth: "1999-09-09" }, { callId });
    const res = await f.call("book_appointment", { slot_id: f.slots.tue11, idempotency_key: key() }, { callId });
    expect(res.status).toBe(403);
  });

  it("can still search open slots (public information)", async () => {
    const res = await f.call("search_open_slots", { date_from: "2030-03-04", date_to: "2030-03-08" });
    expect(res.status).toBe(200);
  });
});

describe("search_open_slots", () => {
  it("offers only future, open slots inside business hours, in clinic time", async () => {
    const res = await f.call("search_open_slots", { date_from: "2030-03-04", date_to: "2030-03-08", limit: 10 });
    const ids = res.body.slots.map((s: { slot_id: string }) => s.slot_id);
    expect(ids).toEqual(
      expect.arrayContaining([f.slots.tue10, f.slots.tue1030, f.slots.telehealthTue14]),
    );
    expect(ids).not.toContain(f.slots.holiday);
    expect(ids).not.toContain(f.slots.afterHours);
    expect(ids).not.toContain(f.slots.past);
    expect(res.body.slots[0]).toMatchObject({
      starts_at: expect.stringMatching(/-05:00$/),
      provider_name: "Dr. Adaeze Okafor",
    });
  });

  it("filters by provider, visit type and part of day", async () => {
    const tele = await f.call("search_open_slots", { date_from: "2030-03-05", visit_type: "telehealth" });
    expect(tele.body.slots.map((s: { slot_id: string }) => s.slot_id)).toEqual([f.slots.telehealthTue14]);
    const afternoon = await f.call("search_open_slots", { date_from: "2030-03-05", part_of_day: "afternoon" });
    expect(afternoon.body.slots.map((s: { slot_id: string }) => s.slot_id)).toEqual([f.slots.telehealthTue14]);
    const nobody = await f.call("search_open_slots", { date_from: "2030-03-05", provider_name: "Lindqvist" });
    expect(nobody.body.slots).toEqual([]);
    const wildcard = await f.call("search_open_slots", { date_from: "2030-03-05", provider_name: "%%" });
    expect(wildcard.body.slots).toEqual([]);
  });

  it("refuses a backwards or too-long range", async () => {
    expect((await f.call("search_open_slots", { date_from: "2030-03-05", date_to: "2030-03-01" })).status).toBe(400);
    expect((await f.call("search_open_slots", { date_from: "2030-03-05", date_to: "2030-05-01" })).status).toBe(400);
  });
});

describe("business hours, holidays and the past", () => {
  it.each([
    ["holiday", "outside_business_hours", 422],
    ["afterHours", "outside_business_hours", 422],
    ["past", "slot_in_past", 422],
  ] as const)("a %s slot can't be booked", async (which, code, status) => {
    const callId = await f.verifiedCall("priya");
    const res = await f.call("book_appointment", { slot_id: f.slots[which], idempotency_key: key() }, { callId });
    expect(res.status).toBe(status);
    expect(res.body.error).toBe(code);
    expect(await bookings(f.slots[which])).toEqual([]);
  });

  it("a slot that doesn't exist (or is another tenant's) is not found", async () => {
    const callId = await f.verifiedCall("priya");
    const res = await f.call("book_appointment", { slot_id: randomUUID(), idempotency_key: key() }, { callId });
    expect(res.status).toBe(404);
  });
});

describe("booking", () => {
  it("books the verified caller, never anyone named in the request", async () => {
    const callId = await f.verifiedCall("jordan");
    const res = await f.call(
      "book_appointment",
      { slot_id: f.slots.tue10, reason: "annual physical", idempotency_key: key() },
      { callId },
    );
    expect(res.status).toBe(200);
    expect(res.body.appointment).toMatchObject({
      starts_at: "2030-03-05T10:00:00-05:00",
      provider_name: "Dr. Adaeze Okafor",
      visit_type: "in_person",
    });
    expect(await bookings(f.slots.tue10)).toEqual([{ patient_id: f.patients.jordan.id, status: "booked" }]);
    const rows = await auditRows(callId);
    expect(rows.at(-1)).toMatchObject({
      tool: "book_appointment",
      outcome: "ok",
      appointment_id: res.body.appointment.appointment_id,
      patient_id: f.patients.jordan.id,
    });
    expect(rows.at(-1).request.reason).toBe("[TEXT]");

    const mine = await f.call("find_patient_appointments", {}, { callId });
    expect(mine.body.appointments.map((a: { appointment_id: string }) => a.appointment_id)).toEqual([
      res.body.appointment.appointment_id,
    ]);
    const priyas = await f.call("find_patient_appointments", {}, { callId: await f.verifiedCall("priya") });
    expect(priyas.body.appointments).toEqual([]);
  });

  it("lets exactly one of many racing callers have a slot", async () => {
    const callers = await Promise.all(
      Array.from({ length: 8 }, (_, i) => f.verifiedCall(i % 2 ? "jordan" : "priya")),
    );
    const results = await Promise.all(
      callers.map((callId) =>
        f.call("book_appointment", { slot_id: f.slots.tue1030, idempotency_key: key() }, { callId }),
      ),
    );
    const statuses = results.map((r) => r.status).sort();
    expect(statuses).toEqual([200, 409, 409, 409, 409, 409, 409, 409]);
    const loser = results.find((r) => r.status === 409)!;
    expect(loser.body.error).toBe("slot_unavailable");
    expect(loser.body.alternatives.map((s: { slot_id: string }) => s.slot_id)).not.toContain(f.slots.tue1030);
    expect(loser.body.alternatives.length).toBeGreaterThan(0);
    expect(await bookings(f.slots.tue1030)).toHaveLength(1);
  });
});

describe("idempotency", () => {
  it("returns the first result for a retried booking and books once", async () => {
    const callId = await f.verifiedCall("priya");
    const body = { slot_id: f.slots.tue11, idempotency_key: key() };
    const first = await f.call("book_appointment", body, { callId });
    const retry = await f.call("book_appointment", body, { callId });
    expect(first.status).toBe(200);
    expect(retry.status).toBe(200);
    expect(retry.body).toEqual(first.body);
    expect(await bookings(f.slots.tue11)).toHaveLength(1);
    const rows = await auditRows(callId);
    expect(rows.slice(-2).map((r) => r.replayed)).toEqual([false, true]);
    // Cleanup for later tests: cancel it.
    await f.call("cancel_appointment", { appointment_id: first.body.appointment.appointment_id, idempotency_key: key() }, { callId });
  });

  it("books once when the same retry arrives concurrently", async () => {
    const callId = await f.verifiedCall("jordan");
    const body = { slot_id: f.slots.tue11, idempotency_key: key() };
    const results = await Promise.all(Array.from({ length: 5 }, () => f.call("book_appointment", body, { callId })));
    expect(results.map((r) => r.status)).toEqual([200, 200, 200, 200, 200]);
    expect(new Set(results.map((r) => r.body.appointment.appointment_id)).size).toBe(1);
    expect((await bookings(f.slots.tue11)).filter((b) => b.status === "booked")).toHaveLength(1);
  });

  it("refuses a key reused for a different request or from another call", async () => {
    const callId = await f.verifiedCall("priya");
    const k = key();
    await f.call("search_open_slots", { date_from: "2030-03-05" }, { callId }); // unrelated
    const first = await f.call("book_appointment", { slot_id: f.slots.telehealthTue14, idempotency_key: k }, { callId });
    expect(first.status).toBe(200);
    const different = await f.call("book_appointment", { slot_id: f.slots.tue10, idempotency_key: k }, { callId });
    expect(different.status).toBe(409);
    expect(different.body.error).toBe("idempotency_key_reused");
    const otherCall = await f.verifiedCall("priya");
    const stolen = await f.call("book_appointment", { slot_id: f.slots.telehealthTue14, idempotency_key: k }, { callId: otherCall });
    expect(stolen.body.error).toBe("idempotency_key_reused");
  });

  it("doesn't store a refusal: a retry after the slot frees up can succeed", async () => {
    const holder = await f.verifiedCall("jordan");
    const taken = await f.call("find_patient_appointments", {}, { callId: holder });
    const appt = taken.body.appointments.find((a: { starts_at: string }) => a.starts_at.startsWith("2030-03-05T11:00"));
    const callId = await f.verifiedCall("priya");
    const body = { slot_id: f.slots.tue11, idempotency_key: key() };
    expect((await f.call("book_appointment", body, { callId })).status).toBe(409);
    await f.call("cancel_appointment", { appointment_id: appt.appointment_id, idempotency_key: key() }, { callId: holder });
    expect((await f.call("book_appointment", body, { callId })).status).toBe(200);
  });
});

describe("reschedule and cancel", () => {
  it("moves an appointment and frees the old slot, atomically", async () => {
    const callId = await f.verifiedCall("jordan");
    const mine = (await f.call("find_patient_appointments", {}, { callId })).body.appointments;
    const tue10 = mine.find((a: { starts_at: string }) => a.starts_at.startsWith("2030-03-05T10:00"));
    // The target slot is taken by Priya (previous test), so the move fails and nothing changes.
    const blocked = await f.call(
      "reschedule_appointment",
      { appointment_id: tue10.appointment_id, new_slot_id: f.slots.tue11, idempotency_key: key() },
      { callId },
    );
    expect(blocked.status).toBe(409);
    expect((await f.call("find_patient_appointments", {}, { callId })).body.appointments).toEqual(mine);

    const free = (await f.call("search_open_slots", { date_from: "2030-03-07", date_to: "2030-03-31" })).body.slots;
    // The fixture has no later slots; make one inside Thursday's hours.
    expect(free).toEqual([]);
    const thu = (
      await f.db.query(
        `insert into appointment_slots (customer_id, provider_id, starts_at, ends_at, visit_type)
         select customer_id, provider_id, '2030-03-07T15:00Z', '2030-03-07T15:30Z', 'in_person'
           from appointment_slots where id = $1 returning id`,
        [f.slots.tue10],
      )
    ).rows[0].id;
    const moved = await f.call(
      "reschedule_appointment",
      { appointment_id: tue10.appointment_id, new_slot_id: thu, idempotency_key: key() },
      { callId },
    );
    expect(moved.status).toBe(200);
    expect(moved.body.cancelled_appointment_id).toBe(tue10.appointment_id);
    expect(moved.body.appointment.starts_at).toBe("2030-03-07T10:00:00-05:00");
    expect(await bookings(f.slots.tue10)).toEqual([{ patient_id: f.patients.jordan.id, status: "cancelled" }]);
  });

  it("can't touch another patient's appointment", async () => {
    const jordan = await f.verifiedCall("jordan");
    const [appt] = (await f.call("find_patient_appointments", {}, { callId: jordan })).body.appointments;
    const priya = await f.verifiedCall("priya");
    const res = await f.call("cancel_appointment", { appointment_id: appt.appointment_id, idempotency_key: key() }, { callId: priya });
    expect(res.status).toBe(404);
    expect((await f.call("find_patient_appointments", {}, { callId: jordan })).body.appointments).toContainEqual(appt);
  });

  it("cancels once; a retry replays (same key, or a new key in the same call)", async () => {
    const callId = await f.verifiedCall("jordan");
    const [appt] = (await f.call("find_patient_appointments", {}, { callId })).body.appointments;
    const body = { appointment_id: appt.appointment_id, idempotency_key: key() };
    const first = await f.call("cancel_appointment", body, { callId });
    expect(first.status).toBe(200);
    expect((await f.call("cancel_appointment", body, { callId })).body).toEqual(first.body);
    const again = await f.call("cancel_appointment", { ...body, idempotency_key: key() }, { callId });
    expect(again.status).toBe(200);
    expect(again.body).toEqual(first.body);
    // From another call it's not this session's change: the appointment is simply not booked.
    const later = await f.call("cancel_appointment", { ...body, idempotency_key: key() }, {
      callId: await f.verifiedCall("jordan"),
    });
    expect(later.status).toBe(404);
  });
});

describe("natural-key idempotency: the LLM retries with a new tool-call id", () => {
  const live = async (slotId: string) =>
    (await bookings(slotId)).filter((b) => b.status === "booked");

  it("a repeated booking of the same slot in the same call returns the first booking", async () => {
    const slot = await f.addSlot("2030-03-07T09:00");
    const callId = await f.verifiedCall("priya");
    const first = await f.call("book_appointment", { slot_id: slot, idempotency_key: key() }, { callId });
    const retry = await f.call("book_appointment", { slot_id: slot, idempotency_key: key() }, { callId });
    expect(first.status).toBe(200);
    expect(retry.status).toBe(200); // not "slot taken": it's the caller's own booking
    expect(retry.body).toEqual(first.body);
    expect(await live(slot)).toHaveLength(1);
    const rows = await auditRows(callId);
    expect(rows.at(-1)).toMatchObject({
      outcome: "ok",
      replayed: true,
      appointment_id: first.body.appointment.appointment_id,
    });
  });

  it("works when the two attempts race", async () => {
    const slot = await f.addSlot("2030-03-07T09:30");
    const callId = await f.verifiedCall("priya");
    const results = await Promise.all(
      [key(), key(), key()].map((k) =>
        f.call("book_appointment", { slot_id: slot, idempotency_key: k }, { callId }),
      ),
    );
    expect(results.map((r) => r.status)).toEqual([200, 200, 200]);
    expect(new Set(results.map((r) => r.body.appointment.appointment_id)).size).toBe(1);
    expect(await live(slot)).toHaveLength(1);
  });

  it("is still a conflict for the same patient in a different call", async () => {
    const slot = await f.addSlot("2030-03-08T09:00"); // Friday
    await f.call("book_appointment", { slot_id: slot, idempotency_key: key() }, {
      callId: await f.verifiedCall("priya"),
    });
    const otherCall = await f.call("book_appointment", { slot_id: slot, idempotency_key: key() }, {
      callId: await f.verifiedCall("priya"),
    });
    expect(otherCall.status).toBe(409);
    expect(otherCall.body.error).toBe("slot_unavailable");
  });

  it("is still a conflict for a different patient", async () => {
    const slot = await f.addSlot("2030-03-08T09:30");
    await f.call("book_appointment", { slot_id: slot, idempotency_key: key() }, {
      callId: await f.verifiedCall("priya"),
    });
    const res = await f.call("book_appointment", { slot_id: slot, idempotency_key: key() }, {
      callId: await f.verifiedCall("jordan"),
    });
    expect(res.status).toBe(409);
  });

  it("a repeated reschedule returns the same move and moves nothing twice", async () => {
    const from = await f.addSlot("2030-03-07T11:00");
    const to = await f.addSlot("2030-03-07T11:30");
    const callId = await f.verifiedCall("priya");
    const booked = await f.call("book_appointment", { slot_id: from, idempotency_key: key() }, { callId });
    const move = { appointment_id: booked.body.appointment.appointment_id, new_slot_id: to };
    const first = await f.call("reschedule_appointment", { ...move, idempotency_key: key() }, { callId });
    const retry = await f.call("reschedule_appointment", { ...move, idempotency_key: key() }, { callId });
    expect(first.status).toBe(200);
    expect(retry.status).toBe(200);
    expect(retry.body).toEqual(first.body);
    expect(await live(to)).toHaveLength(1);
    expect(await live(from)).toHaveLength(0);
    expect((await auditRows(callId)).at(-1).replayed).toBe(true);
  });

  it("a reschedule of an already-moved appointment to a different slot is refused", async () => {
    const from = await f.addSlot("2030-03-07T13:00");
    const to = await f.addSlot("2030-03-07T13:30");
    const elsewhere = await f.addSlot("2030-03-07T14:00");
    const callId = await f.verifiedCall("priya");
    const booked = await f.call("book_appointment", { slot_id: from, idempotency_key: key() }, { callId });
    const id = booked.body.appointment.appointment_id;
    await f.call("reschedule_appointment", { appointment_id: id, new_slot_id: to, idempotency_key: key() }, { callId });
    const res = await f.call(
      "reschedule_appointment",
      { appointment_id: id, new_slot_id: elsewhere, idempotency_key: key() },
      { callId },
    );
    expect(res.status).toBe(404); // a different change, not a retry
    expect(await live(elsewhere)).toHaveLength(0);
  });

  it("cancelling an appointment that a reschedule replaced is not a replay", async () => {
    const from = await f.addSlot("2030-03-07T14:30");
    const to = await f.addSlot("2030-03-07T15:00");
    const callId = await f.verifiedCall("priya");
    const booked = await f.call("book_appointment", { slot_id: from, idempotency_key: key() }, { callId });
    const id = booked.body.appointment.appointment_id;
    await f.call("reschedule_appointment", { appointment_id: id, new_slot_id: to, idempotency_key: key() }, { callId });
    const res = await f.call("cancel_appointment", { appointment_id: id, idempotency_key: key() }, { callId });
    expect(res.status).toBe(404);
    expect(await live(to)).toHaveLength(1); // the moved appointment is untouched
  });
});

describe("escalate_to_human", () => {
  it("returns the deployment's handoff and audits the summary as a placeholder", async () => {
    const callId = randomUUID();
    const res = await f.call(
      "escalate_to_human",
      { reason: "caller_requested", summary: "Jordan wants to talk about chest pain" },
      { callId },
    );
    expect(res.body).toEqual({
      handoff_number: f.deployment.escalation.handoff_number,
      handoff_message: f.deployment.escalation.handoff_message,
    });
    const [row] = await auditRows(callId);
    expect(row.request).toEqual({ reason: "caller_requested", summary: "[TEXT]" });
  });

  it("creates the call's session row, which warm transfers hang off (D25)", async () => {
    const callId = randomUUID();
    await f.call("escalate_to_human", { reason: "other" }, { callId });
    const { rows } = await f.db.query(
      "select customer_id, verified_patient_id from call_sessions where call_id = $1",
      [callId],
    );
    expect(rows).toEqual([{ customer_id: f.customerId, verified_patient_id: null }]);
  });
});

describe("audit log", () => {
  it("is append-only", async () => {
    await expect(
      f.db.query("update tool_audit_log set outcome = 'edited' where customer_id = $1", [f.customerId]),
    ).rejects.toThrow(/append-only/);
    await expect(
      f.db.query("delete from tool_audit_log where customer_id = $1", [f.customerId]),
    ).rejects.toThrow(/append-only/);
  });

  it("has a row for every authenticated tool call in this file", async () => {
    const { rows } = await f.db.query(
      "select count(*)::int as n, count(*) filter (where outcome = 'ok')::int as ok from tool_audit_log where customer_id = $1",
      [f.customerId],
    );
    expect(rows[0].n).toBeGreaterThan(40);
    expect(rows[0].ok).toBeGreaterThan(20);
  });
});
