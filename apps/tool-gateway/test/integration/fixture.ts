/**
 * A throwaway tenant per test file: its own customer id, providers, patients and slots, and a
 * deployment that differs from the clinic only in id and a known holiday. The clock is fixed at
 * Monday 2030-03-04 10:00 New York time (EST, UTC-5), before the DST change on 2030-03-10.
 */
import "reflect-metadata";
import { randomUUID } from "node:crypto";
import { join } from "node:path";
import type { INestApplication } from "@nestjs/common";
import { Test } from "@nestjs/testing";
import pg from "pg";
import request from "supertest";
import { AppModule } from "../../src/app.module.js";
import {
  type DeploymentContext,
  deploymentContext,
  type GatewayConfig,
  loadDeployment,
  repoRoot,
} from "../../src/config.js";
import type { ToolName } from "../../src/contract.js";
import type { Deployment } from "../../src/generated/deployment.js";
import { ToolErrorFilter } from "../../src/http-error.filter.js";

export const TOKEN = "integration-test-token-0123456789abcdef";
export const NOW = new Date("2030-03-04T15:00:00Z");
export const HOLIDAY = "2030-03-06"; // a Wednesday

export const local = (wall: string) => new Date(`${wall}-05:00`); // EST wall clock -> instant

export interface Fixture {
  app: INestApplication;
  db: pg.Pool;
  customerId: string;
  deployment: Deployment;
  patients: Record<"jordan" | "priya" | "twinA" | "twinB", { id: string; name: string; dob: string }>;
  slots: Record<
    "tue10" | "tue1030" | "tue11" | "holiday" | "afterHours" | "past" | "telehealthTue14",
    string
  >;
  call: (
    tool: ToolName | string,
    body: unknown,
    opts?: { callId?: string; token?: string | null },
  ) => request.Test;
  verifiedCall: (who: keyof Fixture["patients"]) => Promise<string>;
  /** Another open in-hours slot, e.g. "2030-03-07T09:00" (a Thursday). */
  addSlot: (wall: string) => Promise<string>;
  close: () => Promise<void>;
}

export async function setup(
  overrides: (d: Deployment) => Deployment = (d) => d,
  others: DeploymentContext[] = [], // more deployments served by the same gateway
  extra: Partial<GatewayConfig> = {},
): Promise<Fixture> {
  const url = process.env.DATABASE_URL;
  if (!url) throw new Error("DATABASE_URL not set; run via `make gateway-test` after `make up`");
  const customerId = `gw-test-${randomUUID().slice(0, 8)}`;
  const clinic = loadDeployment(join(repoRoot(), "deployments/clinic-demo/deployment.yaml"));
  const deployment = overrides({
    ...clinic,
    customer: { ...clinic.customer, id: customerId },
    business_hours: { ...clinic.business_hours, holidays: [HOLIDAY] },
  });
  const config: GatewayConfig = {
    port: 0,
    host: "127.0.0.1",
    databaseUrl: url,
    deployments: [deploymentContext(deployment, TOKEN), ...others],
    ...extra,
  };
  const db = new pg.Pool({ connectionString: url, max: 4 });

  const one = async (sql: string, params: unknown[]) =>
    ((await db.query<{ id: string }>(sql, params)).rows[0] as { id: string }).id;
  const provider = await one(
    "insert into providers (customer_id, full_name, specialty) values ($1, 'Dr. Adaeze Okafor', 'Family Medicine') returning id",
    [customerId],
  );
  const patient = async (first: string, last: string, dob: string, n: number) => ({
    id: await one(
      `insert into patients (customer_id, mrn, first_name, last_name, date_of_birth, phone_e164)
       values ($1, $2, $3, $4, $5, $6) returning id`,
      [customerId, `DEMO-T${n}`, first, last, dob, `+120255501${10 + n}`],
    ),
    name: `${first} ${last}`,
    dob,
  });
  const patients = {
    jordan: await patient("Jordan", "Testwell", "1980-01-02", 1),
    priya: await patient("Priya", "Sampleton", "1975-05-06", 2),
    twinA: await patient("Sam", "Mockridge", "1990-03-05", 3),
    twinB: await patient("Sam", "Mockridge", "1990-03-05", 4),
  };
  const slot = (wall: string, visit = "in_person") => {
    const start = local(wall);
    return one(
      `insert into appointment_slots (customer_id, provider_id, starts_at, ends_at, visit_type)
       values ($1, $2, $3, $4, $5) returning id`,
      [customerId, provider, start, new Date(start.getTime() + 30 * 60_000), visit],
    );
  };
  const slots = {
    tue10: await slot("2030-03-05T10:00"),
    tue1030: await slot("2030-03-05T10:30"),
    tue11: await slot("2030-03-05T11:00"),
    telehealthTue14: await slot("2030-03-05T14:00", "telehealth"),
    holiday: await slot(`${HOLIDAY}T10:00`),
    afterHours: await slot("2030-03-05T18:00"), // Tuesday closes at 17:00
    past: await slot("2030-03-04T09:00"), // an hour before NOW
  };

  const moduleRef = await Test.createTestingModule({
    imports: [AppModule.forRoot(config, () => NOW)],
  }).compile();
  const app = moduleRef.createNestApplication();
  app.useGlobalFilters(new ToolErrorFilter());
  await app.init();

  const call: Fixture["call"] = (tool, body, opts = {}) => {
    let r = request(app.getHttpServer())
      .post(`/tools/${tool}`)
      .set("X-Call-Id", opts.callId ?? randomUUID())
      .send(body as object);
    if (opts.token !== null) r = r.set("Authorization", `Bearer ${opts.token ?? TOKEN}`);
    return r;
  };
  const verifiedCall = async (who: keyof typeof patients) => {
    const callId = randomUUID();
    const p = patients[who];
    const res = await call("verify_caller", { full_name: p.name, date_of_birth: p.dob }, { callId });
    if (res.body.verified !== true) throw new Error(`could not verify ${who}`);
    return callId;
  };

  const close = async () => {
    await app.close();
    const c = await db.connect();
    try {
      await c.query("begin");
      await c.query("set local ringleader.audit_purge = 'on'");
      for (const table of [
        "knowledge_docs", // cascades to knowledge_chunks
        "tool_audit_log",
        "idempotency_keys",
        "call_sessions",
        "appointments",
        "appointment_slots",
        "patients",
        "providers",
      ]) {
        await c.query(`delete from ${table} where customer_id = $1`, [customerId]);
      }
      await c.query("commit");
    } finally {
      c.release();
      await db.end();
    }
  };

  return {
    app,
    db,
    customerId,
    deployment,
    patients,
    slots,
    call,
    verifiedCall,
    addSlot: (wall) => slot(wall),
    close,
  };
}
