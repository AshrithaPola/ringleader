import { Inject, Injectable, Logger } from "@nestjs/common";
import type { Pool, PoolClient } from "pg";
import { CATALOG, TOOL_NAMES, type ToolName, validatorFor } from "../contract.js";
import type { GatewayConfig } from "../config.js";
import { STATUS, ToolFailure } from "../errors.js";
import { redactRequest } from "../redact.js";
import { CLOCK, CONFIG, POOL, type Clock } from "../tokens.js";
import { HANDLERS, requestHash, type ToolContext } from "./handlers.js";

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
  appointmentId?: string;
}

/**
 * Runs one tool call: checks, then the handler in a transaction, then the audit row.
 *
 * Order matters: tool enabled -> call id -> body valid -> verified caller (code, then config)
 * -> idempotency key -> handler. A success commits the booking, the stored idempotent response
 * and the audit row together; a refusal rolls back and is audited on its own.
 */
@Injectable()
export class ToolsService {
  private readonly log = new Logger("tools");

  constructor(
    @Inject(CONFIG) private readonly config: GatewayConfig,
    @Inject(POOL) private readonly pool: Pool,
    @Inject(CLOCK) private readonly clock: Clock,
  ) {}

  async run(name: string, callId: string | undefined, body: unknown): Promise<ToolResult> {
    const started = performance.now();
    if (!(TOOL_NAMES as readonly string[]).includes(name)) {
      // Not audited: the name is attacker-controlled text, not one of our tools.
      return this.refuse(new ToolFailure("tool_not_enabled", "No such tool."));
    }
    const tool = name as ToolName;
    const entry = CATALOG[tool];
    const audit = (fields: AuditFields, client?: PoolClient) =>
      this.audit(tool, callId && UUID.test(callId) ? callId : null, body, entry.request, {
        ...fields,
        started,
        client,
      });

    const failed = async (failure: ToolFailure, extra: Partial<AuditFields> = {}) => {
      await audit({ outcome: failure.code, status: failure.status, ...extra });
      return this.refuse(failure);
    };

    if (!this.config.enabledTools.has(tool)) {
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
    let patientId: string | null = null;
    try {
      await client.query("begin");
      // Every call that uses a tool has a session row: warm transfers (D25) hang off it.
      await client.query(
        `insert into call_sessions (call_id, customer_id) values ($1, $2)
         on conflict (call_id) do nothing`,
        [callId, this.config.deployment.customer.id],
      );
      patientId = await this.verifiedPatient(client, callId);
      const gated =
        entry.requires_verified_caller ||
        this.config.deployment.verification.required_for_tools.includes(tool);
      if (gated && !patientId) {
        throw new ToolFailure(
          "verification_required",
          "The caller must be verified (full name and date of birth) first.",
        );
      }
      const ctx: ToolContext = {
        db: client,
        deployment: this.config.deployment,
        customerId: this.config.deployment.customer.id,
        callId,
        now: this.clock(),
        patientId,
        audit: { patientId },
      };

      const key = typeof req.idempotency_key === "string" ? req.idempotency_key : null;
      if (key) {
        const replay = await this.claimKey(client, tool, callId, key, req);
        if (replay) {
          await audit(
            { outcome: "ok", status: replay.status, replayed: true, patientId },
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
          appointmentId: ctx.audit.appointmentId,
          replayed: ctx.audit.replayed,
        },
        client,
      );
      await client.query("commit");
      return { status: 200, body: response };
    } catch (e) {
      await client.query("rollback").catch(() => undefined);
      if (e instanceof ToolFailure) return failed(e, { patientId });
      this.log.error(`${tool} failed: ${(e as Error).name}`); // never the message: may hold values
      return failed(new ToolFailure("internal", "Something went wrong; please try again."), {
        patientId,
      });
    } finally {
      client.release();
    }
  }

  private async verifiedPatient(client: PoolClient, callId: string): Promise<string | null> {
    const { rows } = await client.query<{ verified_patient_id: string | null }>(
      "select verified_patient_id from call_sessions where call_id = $1 and customer_id = $2",
      [callId, this.config.deployment.customer.id],
    );
    return rows[0]?.verified_patient_id ?? null;
  }

  /**
   * Claim an idempotency key in this transaction, or return the stored response.
   *
   * A second request with the same key blocks on the insert until the first commits (then it
   * sees the stored response) or rolls back (then it claims the key and runs itself).
   */
  private async claimKey(
    client: PoolClient,
    tool: ToolName,
    callId: string,
    key: string,
    req: Record<string, unknown>,
  ): Promise<ToolResult | null> {
    const customerId = this.config.deployment.customer.id;
    const hash = requestHash(tool, req);
    const claimed = await client.query(
      `insert into idempotency_keys
         (customer_id, key, tool, call_id, request_hash, status_code, response)
       values ($1, $2, $3, $4, $5, 0, '{}') on conflict do nothing returning key`,
      [customerId, key, tool, callId, hash],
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
      [customerId, key],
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
    tool: ToolName,
    callId: string | null,
    body: unknown,
    requestDef: string,
    f: AuditFields & { started: number; client?: PoolClient },
  ): Promise<void> {
    await (f.client ?? this.pool).query(
      `insert into tool_audit_log (customer_id, call_id, tool, request, outcome, status_code,
         replayed, patient_id, appointment_id, duration_ms)
       values ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)`,
      [
        this.config.deployment.customer.id,
        callId,
        tool,
        JSON.stringify(redactRequest(requestDef, body)),
        f.outcome,
        f.status,
        f.replayed ?? false,
        f.patientId ?? null,
        f.appointmentId ?? null,
        Math.round(performance.now() - f.started),
      ],
    );
  }

  private refuse(failure: ToolFailure): ToolResult {
    return { status: STATUS[failure.code], body: failure.body() };
  }
}
