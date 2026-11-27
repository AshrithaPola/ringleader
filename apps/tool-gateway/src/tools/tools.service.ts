import { Inject, Injectable, Logger } from "@nestjs/common";
import type { Pool, PoolClient } from "pg";
import { CATALOG, type SubjectKind, TOOL_NAMES, type ToolName, validatorFor } from "../contract.js";
import type { DeploymentContext } from "../config.js";
import { STATUS, ToolFailure } from "../errors.js";
import { redactRequest } from "../redact.js";
import { CLOCK, POOL, type Clock } from "../tokens.js";
import { HANDLERS, requestHash, type Subjects, type ToolContext } from "./handlers.js";

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

export interface ToolResult {
  status: number;
  body: unknown;
}

interface AuditFields {
  outcome: string;
  status: number;
  replayed?: boolean;
  patientId?: string | null;
  employeeId?: string | null;
  appointmentId?: string;
}

/**
 * Runs one tool call for one deployment: checks, then the handler in a transaction, then the
 * audit row.
 *
 * Order matters: tool enabled for this deployment -> call id -> body valid -> the call's session
 * belongs to this deployment -> verified caller of the kind the tool works on (code, then
 * config) -> idempotency key -> handler. A success commits the change, the stored idempotent
 * response and the audit row together; a refusal rolls back and is audited on its own.
 */
@Injectable()
export class ToolsService {
  private readonly log = new Logger("tools");

  constructor(
    @Inject(POOL) private readonly pool: Pool,
    @Inject(CLOCK) private readonly clock: Clock,
  ) {}

  async run(
    dep: DeploymentContext,
    name: string,
    callId: string | undefined,
    body: unknown,
  ): Promise<ToolResult> {
    const started = performance.now();
    if (!(TOOL_NAMES as readonly string[]).includes(name)) {
      // Not audited: the name is attacker-controlled text, not one of our tools.
      return this.refuse(new ToolFailure("tool_not_enabled", "No such tool."));
    }
    const tool = name as ToolName;
    const entry = CATALOG[tool];
    const audit = (fields: AuditFields, client?: PoolClient) =>
      this.audit(dep, tool, callId && UUID.test(callId) ? callId : null, body, entry.request, {
        ...fields,
        started,
        client,
      });

    const failed = async (failure: ToolFailure, extra: Partial<AuditFields> = {}) => {
      await audit({ outcome: failure.code, status: failure.status, ...extra });
      return this.refuse(failure);
    };

    if (!dep.enabledTools.has(tool)) {
      return failed(new ToolFailure("tool_not_enabled", "That tool isn't enabled here."));
    }
    if (!callId || !UUID.test(callId)) {
      return failed(new ToolFailure("invalid_request", "X-Call-Id must be the call's UUID."));
    }
    const validate = validatorFor(entry.request);
    if (!validate(body)) {
      const where = (validate.errors ?? []).map((e) => e.instancePath || e.params?.missingProperty);
      // Field paths only: an error message can echo the rejected value.
      return failed(
        new ToolFailure("invalid_request", `Invalid request: ${[...new Set(where)].join(", ")}`),
      );
    }
    const req = body as Record<string, unknown>;

    const client = await this.pool.connect();
    let subjects: Subjects = { patient: null, employee: null };
    try {
      await client.query("begin");
      subjects = await this.session(client, dep, callId);
      const gated =
        entry.requires_verified_caller || dep.deployment.verification.required_for_tools.includes(tool);
      if (gated && !verifiedFor(subjects, entry.subject)) {
        throw new ToolFailure(
          "verification_required",
          "The caller must be verified first.",
        );
      }
      const ctx: ToolContext = {
        db: client,
        deployment: dep.deployment,
        customerId: dep.customerId,
        callId,
        now: this.clock(),
        patientId: subjects.patient,
        employeeId: subjects.employee,
        audit: { patientId: subjects.patient, employeeId: subjects.employee },
      };

      const key = typeof req.idempotency_key === "string" ? req.idempotency_key : null;
      if (key) {
        const replay = await this.claimKey(client, dep, tool, callId, key, req);
        if (replay) {
          await audit(
            { outcome: "ok", status: replay.status, replayed: true, ...auditSubjects(subjects) },
            client,
          );
          await client.query("commit");
          return replay;
        }
      }

      const response = await HANDLERS[tool](ctx, req as never);
      if (key) {
        await client.query(
          `update idempotency_keys set status_code = 200, response = $3
            where customer_id = $1 and key = $2`,
          [ctx.customerId, key, JSON.stringify(response)],
        );
      }
      await audit(
        {
          outcome: "ok",
          status: 200,
          patientId: ctx.audit.patientId,
          employeeId: ctx.audit.employeeId,
          appointmentId: ctx.audit.appointmentId,
          replayed: ctx.audit.replayed,
        },
        client,
      );
      await client.query("commit");
      return { status: 200, body: response };
    } catch (e) {
      await client.query("rollback").catch(() => undefined);
      if (e instanceof ToolFailure) return failed(e, auditSubjects(subjects));
      this.log.error(`${tool} failed: ${(e as Error).name}`); // never the message: may hold values
      return failed(
        new ToolFailure("internal", "Something went wrong; please try again."),
        auditSubjects(subjects),
      );
    } finally {
      client.release();
    }
  }

  /**
   * The call's session: created on its first tool call (warm transfers hang off it, D25), and
   * refused if it belongs to another deployment, so one customer's call can never act through
   * another customer's tools or see whom it verified as (D26).
   */
  private async session(
    client: PoolClient,
    dep: DeploymentContext,
    callId: string,
  ): Promise<Subjects> {
    await client.query(
      `insert into call_sessions (call_id, customer_id) values ($1, $2)
       on conflict (call_id) do nothing`,
      [callId, dep.customerId],
    );
    const { rows } = await client.query<{
      customer_id: string;
      verified_patient_id: string | null;
      verified_employee_id: string | null;
    }>(
      `select customer_id, verified_patient_id, verified_employee_id
         from call_sessions where call_id = $1`,
      [callId],
    );
    const row = rows[0]!;
    if (row.customer_id !== dep.customerId) {
      throw new ToolFailure("wrong_deployment", "This call belongs to another deployment.");
    }
    return { patient: row.verified_patient_id, employee: row.verified_employee_id };
  }

  /**
   * Claim an idempotency key in this transaction, or return the stored response.
   *
   * A second request with the same key blocks on the insert until the first commits (then it
   * sees the stored response) or rolls back (then it claims the key and runs itself).
   */
  private async claimKey(
    client: PoolClient,
    dep: DeploymentContext,
    tool: ToolName,
    callId: string,
    key: string,
    req: Record<string, unknown>,
  ): Promise<ToolResult | null> {
    const hash = requestHash(tool, req);
    const claimed = await client.query(
      `insert into idempotency_keys
         (customer_id, key, tool, call_id, request_hash, status_code, response)
       values ($1, $2, $3, $4, $5, 0, '{}') on conflict do nothing returning key`,
      [dep.customerId, key, tool, callId, hash],
    );
    if (claimed.rowCount) return null;
    const { rows } = await client.query<{
      tool: string;
      call_id: string;
      request_hash: string;
      status_code: number;
      response: unknown;
    }>(
      `select tool, call_id, request_hash, status_code, response from idempotency_keys
        where customer_id = $1 and key = $2`,
      [dep.customerId, key],
    );
    const prior = rows[0]!;
    if (prior.tool !== tool || prior.call_id !== callId || prior.request_hash !== hash) {
      throw new ToolFailure(
        "idempotency_key_reused",
        "That idempotency key was already used for a different request.",
      );
    }
    return { status: prior.status_code, body: prior.response };
  }

  private async audit(
    dep: DeploymentContext,
    tool: ToolName,
    callId: string | null,
    body: unknown,
    requestDef: string,
    f: AuditFields & { started: number; client?: PoolClient },
  ): Promise<void> {
    await (f.client ?? this.pool).query(
      `insert into tool_audit_log (customer_id, call_id, tool, request, outcome, status_code,
         replayed, patient_id, employee_id, appointment_id, duration_ms)
       values ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)`,
      [
        dep.customerId,
        callId,
        tool,
        JSON.stringify(redactRequest(requestDef, body)),
        f.outcome,
        f.status,
        f.replayed ?? false,
        f.patientId ?? null,
        f.employeeId ?? null,
        f.appointmentId ?? null,
        Math.round(performance.now() - f.started),
      ],
    );
  }

  private refuse(failure: ToolFailure): ToolResult {
    return { status: STATUS[failure.code], body: failure.body() };
  }
}

/** A tool on patients needs a verified patient, on employees a verified employee. */
function verifiedFor(subjects: Subjects, kind: SubjectKind | null): boolean {
  if (kind) return subjects[kind] !== null;
  return subjects.patient !== null || subjects.employee !== null; // config-gated generic tool
}

function auditSubjects(s: Subjects): Partial<AuditFields> {
  return { patientId: s.patient, employeeId: s.employee };
}
