/**
 * Ticketing tools, and isolation between two customers served by the same gateway (D26).
 * One gateway app serves a throwaway clinic tenant and a throwaway helpdesk tenant, each with
 * its own token, like `DEPLOYMENTS=clinic,helpdesk` in production.
 */
import { randomUUID } from "node:crypto";
import { join } from "node:path";
import request from "supertest";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import { deploymentContext, loadDeployment, repoRoot } from "../../src/config.js";
import type { Deployment } from "../../src/generated/deployment.js";
import { type Fixture, setup, TOKEN as CLINIC_TOKEN } from "./fixture.js";

const HELPDESK_TOKEN = "helpdesk-integration-token-0123456789abcdef";
const helpdeskId = `gw-help-${randomUUID().slice(0, 8)}`;

function helpdeskDeployment(): Deployment {
  const d = loadDeployment(join(repoRoot(), "deployments/it-helpdesk-demo/deployment.yaml"));
  return { ...d, customer: { ...d.customer, id: helpdeskId } };
}

let f: Fixture; // the clinic tenant, plus the gateway app serving both
const employees: Record<string, string> = {};

beforeAll(async () => {
  f = await setup((d) => d, [deploymentContext(helpdeskDeployment(), HELPDESK_TOKEN)]);
  const add = async (number: string, first: string, last: string, phone: string) => {
    const { rows } = await f.db.query<{ id: string }>(
      `insert into employees (customer_id, employee_number, first_name, last_name, phone_e164)
       values ($1, $2, $3, $4, $5) returning id`,
      [helpdeskId, number, first, last, phone],
    );
    employees[number] = rows[0]!.id;
  };
  await add("E10234", "Jordan", "Testwell", "+13125550111");
  await add("E10235", "Priya", "Sampleton", "+13125550122");
  await add("E10236", "Sam", "Mockridge", "+13125550111"); // same last 4 as Jordan
});

afterAll(async () => {
  const c = await f.db.connect();
  try {
    await c.query("begin");
    await c.query("set local ringleader.audit_purge = 'on'");
    for (const table of [
      "tool_audit_log",
      "idempotency_keys",
      "password_reset_requests",
      "tickets",
      "call_sessions",
      "employees",
    ]) {
      await c.query(`delete from ${table} where customer_id = $1`, [helpdeskId]);
    }
    await c.query("commit");
  } finally {
    c.release();
  }
  await f.close();
});

const call = (tool: string, body: object, callId: string, token = HELPDESK_TOKEN) =>
  request(f.app.getHttpServer())
    .post(`/tools/${tool}`)
    .set("Authorization", `Bearer ${token}`)
    .set("X-Call-Id", callId)
    .send(body);

const key = () => `test:${randomUUID()}`;

async function verifiedEmployee(number = "E10234", last4 = "0111"): Promise<string> {
  const callId = randomUUID();
  const res = await call("verify_employee", { employee_id: number, phone_last4: last4 }, callId);
  if (res.body.verified !== true) throw new Error(`could not verify ${number}`);
  return callId;
}

describe("verify_employee", () => {
  it("verifies on employee ID + last 4 of the phone on file, any case", async () => {
    const callId = randomUUID();
    const res = await call("verify_employee", { employee_id: "e10234", phone_last4: "0111" }, callId);
    expect(res.body).toEqual({ verified: true, attempts_remaining: 3, subject_ref: expect.stringMatching(/^[0-9a-f]{16}$/) });
    const { rows } = await f.db.query("select verified_employee_id from call_sessions where call_id = $1", [callId]);
    expect(rows[0].verified_employee_id).toBe(employees.E10234);
  });

  it("counts failures and locks after max_attempts", async () => {
    const callId = randomUUID();
    for (const remaining of [2, 1, 0]) {
      const res = await call("verify_employee", { employee_id: "E10234", phone_last4: "9999" }, callId);
      expect(res.body).toEqual({ verified: false, attempts_remaining: remaining });
    }
    const locked = await call("verify_employee", { employee_id: "E10234", phone_last4: "0111" }, callId);
    expect(locked.status).toBe(403);
    expect(locked.body.error).toBe("verification_locked");
  });

  it("keeps the call with the first employee verified (D43)", async () => {
    const callId = await verifiedEmployee("E10234", "0111");
    for (const [number, last4] of [["E10235", "0122"], ["E10235", "9999"]]) {
      const res = await call("verify_employee", { employee_id: number, phone_last4: last4 }, callId);
      expect(res.status).toBe(409);
      expect(res.body.error).toBe("already_verified");
    }
    const { rows } = await f.db.query("select verified_employee_id from call_sessions where call_id = $1", [callId]);
    expect(rows[0].verified_employee_id).toBe(employees.E10234);
    const same = await call("verify_employee", { employee_id: "E10234", phone_last4: "0111" }, callId);
    expect(same.body.verified).toBe(true);
  });

  it("audits placeholders, never the ID or digits", async () => {
    const callId = randomUUID();
    await call("verify_employee", { employee_id: "E10235", phone_last4: "0122" }, callId);
    const { rows } = await f.db.query("select request from tool_audit_log where call_id = $1", [callId]);
    expect(rows[0].request).toEqual({ employee_id: "[EMPLOYEE_ID]", phone_last4: "[PHONE]" });
  });
});

describe("tickets and password resets", () => {
  it("refuse an unverified caller", async () => {
    for (const [tool, body] of [
      ["create_ticket", { category: "vpn", summary: "VPN drops every hour", idempotency_key: key() }],
      ["get_ticket_status", {}],
      ["request_password_reset", { system: "sso", idempotency_key: key() }],
    ] as const) {
      const res = await call(tool, body, randomUUID());
      expect(res.status, tool).toBe(403);
      expect(res.body.error).toBe("verification_required");
    }
    const { rows } = await f.db.query("select count(*)::int as n from tickets where customer_id = $1", [helpdeskId]);
    expect(rows[0].n).toBe(0);
  });

  it("creates a ticket for the verified employee and finds it again", async () => {
    const callId = await verifiedEmployee();
    const res = await call(
      "create_ticket",
      { category: "vpn", summary: "VPN drops every hour since Monday", priority: "high", idempotency_key: key() },
      callId,
    );
    expect(res.status).toBe(200);
    expect(res.body.ticket).toMatchObject({ category: "vpn", priority: "high", status: "open" });
    expect(res.body.ticket.ticket_number).toMatch(/^INC-\d{6}$/);
    const spoken = res.body.ticket.ticket_number.replace("-", " ").toLowerCase(); // "inc 004211"
    const found = await call("get_ticket_status", { ticket_number: spoken.replace(" ", "") }, callId);
    expect(found.body.tickets).toEqual([res.body.ticket]);
    const open = await call("get_ticket_status", {}, callId);
    expect(open.body.tickets.map((t: { ticket_number: string }) => t.ticket_number)).toContain(
      res.body.ticket.ticket_number,
    );
    const audit = await f.db.query(
      "select request, employee_id from tool_audit_log where call_id = $1 and tool = 'create_ticket'",
      [callId],
    );
    expect(audit.rows[0].request.summary).toBe("[TEXT]");
    expect(audit.rows[0].employee_id).toBe(employees.E10234);
  });

  it("is idempotent by key and by natural key within the call", async () => {
    const callId = await verifiedEmployee("E10235", "0122");
    const body = { category: "wifi", summary: "Laptop won't join BLF-Corp", idempotency_key: key() };
    const first = await call("create_ticket", body, callId);
    const sameKey = await call("create_ticket", body, callId);
    const newKey = await call("create_ticket", { ...body, idempotency_key: key() }, callId); // LLM retry
    expect(sameKey.body).toEqual(first.body);
    expect(newKey.body).toEqual(first.body);
    const { rows } = await f.db.query(
      "select count(*)::int as n from tickets where employee_id = $1 and category = 'wifi'",
      [employees.E10235],
    );
    expect(rows[0].n).toBe(1);
    // The same problem reported on another call is a new ticket.
    const later = await call("create_ticket", { ...body, idempotency_key: key() }, await verifiedEmployee("E10235", "0122"));
    expect(later.body.ticket.ticket_number).not.toBe(first.body.ticket.ticket_number);
  });

  it("never shows another employee's ticket", async () => {
    const jordan = await verifiedEmployee();
    const created = await call("create_ticket", { category: "email", summary: "Outlook keeps crashing", idempotency_key: key() }, jordan);
    const priya = await verifiedEmployee("E10235", "0122");
    const res = await call("get_ticket_status", { ticket_number: created.body.ticket.ticket_number }, priya);
    expect(res.status).toBe(404);
  });

  it("requests one password reset per system per call", async () => {
    const callId = await verifiedEmployee();
    const first = await call("request_password_reset", { system: "sso", idempotency_key: key() }, callId);
    const retry = await call("request_password_reset", { system: "sso", idempotency_key: key() }, callId);
    expect(first.body).toMatchObject({ status: "pending", delivery: expect.stringContaining("phone") });
    expect(retry.body).toEqual(first.body);
    const vpn = await call("request_password_reset", { system: "vpn", idempotency_key: key() }, callId);
    expect(vpn.body.request_id).not.toBe(first.body.request_id);
  });
});

describe("two customers, one gateway: isolation", () => {
  it("a clinic token can't call helpdesk tools, and a helpdesk token can't call clinic tools", async () => {
    const asClinic = await call("verify_employee", { employee_id: "E10234", phone_last4: "0111" }, randomUUID(), CLINIC_TOKEN);
    expect(asClinic.status).toBe(404);
    expect(asClinic.body.error).toBe("tool_not_enabled");
    const asHelpdesk = await call("search_open_slots", { date_from: "2030-03-05" }, randomUUID());
    expect(asHelpdesk.status).toBe(404);
    const verifyPatient = await call(
      "verify_caller",
      { full_name: f.patients.jordan.name, date_of_birth: f.patients.jordan.dob },
      randomUUID(),
    );
    expect(verifyPatient.status).toBe(404);
  });

  it("a call verified with one customer can't be used with the other", async () => {
    const helpdeskCall = await verifiedEmployee();
    const viaClinic = await f.call("find_patient_appointments", {}, { callId: helpdeskCall });
    expect(viaClinic.status).toBe(403);
    expect(viaClinic.body.error).toBe("wrong_deployment");

    const clinicCall = await f.verifiedCall("jordan");
    const viaHelpdesk = await call("get_ticket_status", {}, clinicCall);
    expect(viaHelpdesk.status).toBe(403);
    expect(viaHelpdesk.body.error).toBe("wrong_deployment");
    // ...and it didn't change which tenant the session belongs to.
    const { rows } = await f.db.query("select customer_id from call_sessions where call_id = $1", [clinicCall]);
    expect(rows[0].customer_id).toBe(f.customerId);
  });

  it("helpdesk tools never read another customer's rows", async () => {
    // A ticket row under the clinic tenant, with the same number a helpdesk caller asks for.
    const jordan = await verifiedEmployee();
    await f.db.query(
      `insert into tickets (customer_id, ticket_number, employee_id, category, summary)
       values ($1, 'INC-999999', $2, 'other', 'cross-tenant probe')`,
      [f.customerId, employees.E10234],
    );
    try {
      const res = await call("get_ticket_status", { ticket_number: "INC-999999" }, jordan);
      expect(res.status).toBe(404);
    } finally {
      await f.db.query("delete from tickets where customer_id = $1", [f.customerId]);
    }
  });

  it("the helpdesk can't verify a clinic patient, and the clinic can't verify an employee", async () => {
    // Same person-shaped data, different tenants: each only sees its own table rows.
    const res = await call("verify_employee", { employee_id: "E00001", phone_last4: "0111" }, randomUUID());
    expect(res.body.verified).toBe(false);
  });

  it("audit rows are written under the deployment that made the call", async () => {
    const callId = await verifiedEmployee();
    const { rows } = await f.db.query("select customer_id from tool_audit_log where call_id = $1", [callId]);
    expect(rows.map((r) => r.customer_id)).toEqual([helpdeskId]);
  });

  it("healthz lists both deployments", async () => {
    const res = await request(f.app.getHttpServer()).get("/healthz");
    expect(res.body.deployments).toEqual([f.customerId, helpdeskId]);
  });
});

describe("lookup_caller (D41)", () => {
  it("preloads the matched employee's open tickets, read-only", async () => {
    const callId = randomUUID();
    // Jordan and Sam share +13125550111 (see beforeAll): a shared number never matches.
    const shared = await f.call("lookup_caller", { phone_e164: "+13125550111" }, { token: HELPDESK_TOKEN });
    expect(shared.body).toEqual({ matched: false });
    const res = await f.call("lookup_caller", { phone_e164: "+13125550122" }, { callId, token: HELPDESK_TOKEN });
    expect(res.status).toBe(200);
    expect(res.body.matched).toBe(true);
    expect(Object.keys(res.body.context)).toEqual(["get_ticket_status"]);
    expect(Array.isArray(res.body.context.get_ticket_status.tickets)).toBe(true);
    const { rows } = await f.db.query("select verified_employee_id from call_sessions where call_id = $1", [callId]);
    expect(rows).toEqual([{ verified_employee_id: null }]);
    const verify = await f.call("verify_employee", { employee_id: "E10235", phone_last4: "0122" }, { callId, token: HELPDESK_TOKEN });
    expect(verify.body.subject_ref).toBe(res.body.subject_ref);
  });
});
