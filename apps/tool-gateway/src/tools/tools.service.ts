import { Inject, Injectable, Logger } from "@nestjs/common";
import type { Pool, PoolClient } from "pg";
import { CATALOG, type SubjectKind, TOOL_NAMES, type ToolName, validatorFor } from "../contract.js";
import type { DeploymentContext } from "../config.js";
import { STATUS, ToolFailure } from "../errors.js";
import { redactRequest } from "../redact.js";
import { CLOCK, POOL, type Clock } from "../tokens.js";
import type { Deployment } from "../generated/deployment.js";
import { HANDLERS, requestHash, type Subjects, type ToolContext } from "./handlers.js";

type RolloutMode = NonNullable<Deployment["rollout_mode"]>;

/** What the dashboard may show of a dry run's response: when and with whom, never who. */
const PREVIEW_FIELDS = new Set(["starts_at", "ends_at", "provider_name", "visit_type", "priority", "category"]);

function previewOf(response: unknown): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  const walk = (v: unknown) => {
    if (typeof v !== "object" || v === null || Array.isArray(v)) return;
    for (const [k, x] of Object.entries(v)) {
      if (PREVIEW_FIELDS.has(k) && (typeof x === "string" || typeof x === "number")) out[k] = x;
      else walk(x);
    }
  };
  walk(response);
  return out;
}

function unreachable(): never {
  throw new Error("a write stage always returns a result");
}

const POLL_MS = 200;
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
 *
 * Staged rollout (D46): a write (changes_records) in a shadow deployment is checked and routed
 * to a person instead of made; in an assisted one it waits for an operator's approval first.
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
    callerGone?: AbortSignal,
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
    const key = typeof req.idempotency_key === "string" ? req.idempotency_key : null;
    const mode: RolloutMode = entry.changes_records ? (dep.deployment.rollout_mode ?? "full") : "full";

    if (mode !== "full" && !key) {
      // Every write's contract requires a key; without one a staged write could never be
      // queued once, so it is refused rather than made.
      return failed(new ToolFailure("invalid_request", "A staged write needs an idempotency key."));
    }
    if (mode === "assisted" && key) {
      // Hold: check the write, queue it for an operator, wait for the decision (D46).
      const held = await this.transact(dep, tool, callId, req, key, "hold", failed, audit);
      if ("result" in held) return held.result;
      const decision = await this.awaitDecision(held.holdId, dep.deployment, callerGone);
      if (decision === "rejected") {
        return failed(
          new ToolFailure(
            "write_rejected",
            "The team didn't approve this change, so it was not made. Don't say it was done; " +
              "offer a transfer or a call back.",
          ),
          held.subjects,
        );
      }
      if (decision === "expired") {
        return failed(
          new ToolFailure(
            "approval_timeout",
            "No one could approve this change in time, so it was not made. Don't say it was " +
              "done; tell the caller someone will follow up.",
          ),
          held.subjects,
        );
      }
      const done = await this.transact(dep, tool, callId, req, key, "write", failed, audit);
      const result = "result" in done ? done.result : unreachable();
      const outcome = result.status === 200 ? "ok" : String((result.body as { error?: string }).error);
      await this.pool.query("update pending_writes set outcome = $2 where id = $1", [
        held.holdId,
        outcome,
      ]);
      return result;
    }
    const stage = mode === "shadow" && key ? "route" : "write";
    const r = await this.transact(dep, tool, callId, req, key, stage, failed, audit);
    return "result" in r ? r.result : unreachable();
  }

  /**
   * One transaction: session, verification gate, idempotency, then by stage:
   * - write: the handler; its change, the stored response and the audit row commit together.
   * - route (shadow): the handler as a dry run (a savepoint rolled back), so a write that would
   *   be refused is refused now; otherwise the write is queued for a person and the call hears
   *   routed_to_human (202), stored under the key like any response.
   * - hold (assisted): the same dry run, then the write is queued as pending and committed so
   *   the dashboard sees it. The key is claimed later, by the write that follows approval.
   */
  private async transact(
    dep: DeploymentContext,
    tool: ToolName,
    callId: string,
    req: Record<string, unknown>,
    key: string | null,
    stage: "write" | "route" | "hold",
    failed: (f: ToolFailure, extra?: Partial<AuditFields>) => Promise<ToolResult>,
    audit: (fields: AuditFields, client?: PoolClient) => Promise<void>,
  ): Promise<{ result: ToolResult } | { holdId: string; subjects: Partial<AuditFields> }> {
    const entry = CATALOG[tool];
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

      if (key) {
        const replay =
          stage === "hold"
            ? await this.storedResponse(client, dep, tool, callId, key, req)
            : await this.claimKey(client, dep, tool, callId, key, req);
        if (replay) {
          const outcome =
            replay.status === 200 ? "ok" : String((replay.body as { error?: string }).error);
          await audit(
            { outcome, status: replay.status, replayed: true, ...auditSubjects(subjects) },
            client,
          );
          await client.query("commit");
          return { result: replay };
        }
      }

      if (stage !== "write") {
        await client.query("savepoint dry_run");
        const preview = await HANDLERS[tool](ctx, req as never);
        await client.query("rollback to savepoint dry_run");
        const summary = {
          request: redactRequest(entry.request, req),
          preview: previewOf(preview),
        };
        const status = stage === "route" ? "routed" : "pending";
        const { rows } = await client.query<{ id: string; status: string }>(
          `insert into pending_writes
             (customer_id, call_id, tool, mode, status, request, summary, idempotency_key)
           values ($1, $2, $3, $4, $5, $6, $7, $8)
           on conflict (customer_id, call_id, idempotency_key)
             do update set customer_id = excluded.customer_id
           returning id, status`,
          [
            dep.customerId,
            callId,
            tool,
            stage === "route" ? "shadow" : "assisted",
            status,
            JSON.stringify(req),
            JSON.stringify(summary),
            key,
          ],
        );
        if (stage === "hold") {
          await client.query("commit");
          return { holdId: rows[0]!.id, subjects: auditSubjects(subjects) };
        }
        const routed = new ToolFailure(
          "routed_to_human",
          "This change was passed to the team, not made. Tell the caller a team member will " +
            "take care of it and confirm with them; don't say it's done.",
        );
        await client.query(
          `update idempotency_keys set status_code = $3, response = $4
            where customer_id = $1 and key = $2`,
          [dep.customerId, key, routed.status, JSON.stringify(routed.body())],
        );
        await audit(
          { outcome: routed.code, status: routed.status, ...auditSubjects(subjects) },
          client,
        );
        await client.query("commit");
        return { result: this.refuse(routed) };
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
      return { result: { status: 200, body: response } };
    } catch (e) {
      await client.query("rollback").catch(() => undefined);
      if (e instanceof ToolFailure) return { result: await failed(e, auditSubjects(subjects)) };
      this.log.error(`${tool} failed: ${(e as Error).name}`); // never the message: may hold values
      return {
        result: await failed(
          new ToolFailure("internal", "Something went wrong; please try again."),
          auditSubjects(subjects),
        ),
      };
    } finally {
      client.release();
    }
  }

  /**
   * assisted: wait for an operator's decision on a held write, up to the deployment's limit.
   * Past it the write expires; an approval that lands at the same moment wins or loses on the
   * row's status, never both (each decision only moves a row out of pending). If the runtime's
   * request closes first (the caller hung up), the write expires as caller_gone (D50): nobody
   * is on the line to hear it was made, so a later approval can't make it.
   */
  private async awaitDecision(
    id: string,
    d: DeploymentContext["deployment"],
    callerGone?: AbortSignal,
  ): Promise<"approved" | "rejected" | "expired"> {
    const deadline = performance.now() + (d.rollout_approval_timeout_s ?? 45) * 1000;
    for (;;) {
      const { rows } = await this.pool.query<{ status: string }>(
        "select status from pending_writes where id = $1",
        [id],
      );
      const status = rows[0]?.status;
      if (status === "approved" || status === "rejected" || status === "expired") return status;
      const why = callerGone?.aborted ? "caller_gone" : performance.now() >= deadline ? "timeout" : null;
      if (why) {
        await this.pool.query(
          `update pending_writes set status = 'expired', decided_at = now(), decided_by = $2
            where id = $1 and status = 'pending'`,
          [id, why],
        );
        continue; // re-read: an approval may have just won
      }
      await new Promise((r) => setTimeout(r, POLL_MS));
    }
  }

  /** A completed response stored under this key, without claiming it (assisted hold). */
  private async storedResponse(
    client: PoolClient,
    dep: DeploymentContext,
    tool: ToolName,
    callId: string,
    key: string,
    req: Record<string, unknown>,
  ): Promise<ToolResult | null> {
    const { rows } = await client.query<{
      tool: string;
      call_id: string;
      request_hash: string;
      status_code: number;
      response: unknown;
    }>(
      `select tool, call_id, request_hash, status_code, response from idempotency_keys
        where customer_id = $1 and key = $2 and status_code <> 0`,
      [dep.customerId, key],
    );
    const prior = rows[0];
    if (!prior) return null;
    if (prior.tool !== tool || prior.call_id !== callId || prior.request_hash !== requestHash(tool, req)) {
      throw new ToolFailure(
        "idempotency_key_reused",
        "That idempotency key was already used for a different request.",
      );
    }
    return { status: prior.status_code, body: prior.response };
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
