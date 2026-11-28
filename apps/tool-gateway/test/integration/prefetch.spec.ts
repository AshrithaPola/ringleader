/**
 * lookup_caller (D41): read-only, never verifies, preloads the read tools' answers for the one
 * record with the calling number, and ties them to verification only through subject_ref.
 */
import { randomUUID } from "node:crypto";
import { afterAll, beforeAll, expect, it } from "vitest";
import { type Fixture, setup } from "./fixture.js";

const JORDAN_PHONE = "+12025550111"; // fixture.ts: +120255501(10 + n), Jordan is n = 1

let f: Fixture;
beforeAll(async () => {
  f = await setup();
});
afterAll(async () => {
  await f.close();
});

it("preloads the matched patient's appointments and an opaque ref, and verifies no one", async () => {
  const callId = await f.verifiedCall("jordan"); // Jordan books once so there is something to find
  expect((await f.call("book_appointment", { slot_id: f.slots.tue10, idempotency_key: randomUUID() }, { callId })).status).toBe(200);

  const lookupCall = randomUUID();
  const res = await f.call("lookup_caller", { phone_e164: JORDAN_PHONE }, { callId: lookupCall });
  expect(res.status).toBe(200);
  expect(res.body.matched).toBe(true);
  expect(res.body.subject_ref).toMatch(/^[0-9a-f]{16}$/);
  expect(res.body.context.find_patient_appointments.appointments).toHaveLength(1);
  expect(Object.keys(res.body.context)).toEqual(["find_patient_appointments"]); // not the helpdesk's

  // Never trusted for verification: the session is still unverified, so reads stay refused.
  const { rows } = await f.db.query("select verified_patient_id from call_sessions where call_id = $1", [lookupCall]);
  expect(rows).toEqual([{ verified_patient_id: null }]);
  expect((await f.call("find_patient_appointments", {}, { callId: lookupCall })).status).toBe(403);
  expect((await f.call("cancel_appointment", { appointment_id: randomUUID(), idempotency_key: randomUUID() }, { callId: lookupCall })).status).toBe(403);

  // Verifying as the same person in that call returns the same ref; another call, another ref.
  const verify = await f.call(
    "verify_caller",
    { full_name: f.patients.jordan.name, date_of_birth: f.patients.jordan.dob },
    { callId: lookupCall },
  );
  expect(verify.body.subject_ref).toBe(res.body.subject_ref);
  const elsewhere = await f.call("lookup_caller", { phone_e164: JORDAN_PHONE });
  expect(elsewhere.body.subject_ref).not.toBe(res.body.subject_ref);
});

it("a different person verifying gets a different ref", async () => {
  const callId = randomUUID();
  const lookup = await f.call("lookup_caller", { phone_e164: JORDAN_PHONE }, { callId });
  const verify = await f.call(
    "verify_caller",
    { full_name: f.patients.priya.name, date_of_birth: f.patients.priya.dob },
    { callId },
  );
  expect(verify.body.verified).toBe(true);
  expect(verify.body.subject_ref).not.toBe(lookup.body.subject_ref);
});

it("returns no match for an unknown or shared number", async () => {
  expect((await f.call("lookup_caller", { phone_e164: "+19995550000" })).body).toEqual({ matched: false });
  await f.db.query("update patients set phone_e164 = $2 where id = $1", [f.patients.twinB.id, "+12025550113"]);
  expect((await f.call("lookup_caller", { phone_e164: "+12025550113" })).body).toEqual({ matched: false });
});

it("audits the read with the number as a placeholder", async () => {
  const callId = randomUUID();
  await f.call("lookup_caller", { phone_e164: JORDAN_PHONE }, { callId });
  const { rows } = await f.db.query("select request, patient_id from tool_audit_log where call_id = $1", [callId]);
  expect(rows).toEqual([{ request: { phone_e164: "[PHONE]" }, patient_id: f.patients.jordan.id }]);
});
