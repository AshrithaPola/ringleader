/**
 * Views for the operator dashboard (D30), read-only but for staged-rollout decisions (D46).
 * Transcripts only ever leave redacted: after both passes (redacted_transcripts, D28) when available, else after the rule pass
 * (transcript_turns.redacted), and never raw text: an unredacted turn comes back withheld.
 */
import { Inject, Injectable } from "@nestjs/common";
import { createHash, timingSafeEqual } from "node:crypto";
import type { Pool } from "pg";
import { CATALOG, type ToolName } from "../contract.js";
import type { GatewayConfig } from "../config.js";
import { ToolFailure } from "../errors.js";
import { CONFIG, POOL } from "../tokens.js";

const digest = (s: string) => createHash("sha256").update(s).digest();

const OUTCOME_LABEL: Partial<Record<ToolName, string>> = {
  book_appointment: "booked",
  reschedule_appointment: "rescheduled",
  cancel_appointment: "cancelled",
  create_ticket: "ticket created",
  request_password_reset: "password reset requested",
};

interface ToolRow {
  tool: ToolName;
  outcome: string;
}
interface TransferRow {
  accepted: boolean;
  settled: boolean;
  caller_gone: boolean;
}

/** One word or phrase for what the call achieved, from its audit and transfer rows. */
export function callOutcome(tools: ToolRow[], transfers: TransferRow[]): string {
  const t = transfers[0];
  if (t) {
    if (t.accepted) return "transferred (warm)";
    if (t.caller_gone) return "caller hung up on hold";
    if (t.settled) return "transferred (cold fallback)";
    return "transfer in progress";
  }
  const done = tools.filter((r) => r.outcome === "ok" && OUTCOME_LABEL[r.tool]);
  if (done.length) return [...new Set(done.map((r) => OUTCOME_LABEL[r.tool]!))].join(", ");
  // Staged rollout (D46): a write handed to a person, or one an operator didn't approve.
  if (tools.some((r) => r.outcome === "routed_to_human")) return "routed to a person";
  if (tools.some((r) => r.outcome === "write_rejected" || r.outcome === "approval_timeout")) {
    return "change not approved";
  }
  if (tools.some((r) => r.tool === "escalate_to_human" && r.outcome === "ok")) return "escalated";
  if (tools.some((r) => CATALOG[r.tool]?.verifies && r.outcome === "ok")) return "verified, no change";
  return "information only";
}

@Injectable()
export class AdminService {
  constructor(
    @Inject(CONFIG) private readonly config: GatewayConfig,
    @Inject(POOL) private readonly pool: Pool,
  ) {}

  private get customers(): string[] {
    return this.config.deployments.map((d) => d.customerId);
  }

  deployments() {
    return this.config.deployments.map(({ deployment: d, customerId, enabledTools }) => ({
      customer_id: customerId,
      name: d.customer.name,
      vertical: d.customer.vertical,
      persona: d.agent.persona_name,
      language: d.agent.language,
      voice: d.providers.tts.voice_id,
      tools: [...enabledTools],
      verification: d.verification,
      business_hours: d.business_hours,
      escalation: { handoff_number: d.escalation.handoff_number, keywords: d.escalation.triggers.keywords ?? [] },
      pii_entities: d.pii_redaction.entities,
      flow: { kind: "yaml", start: d.flow.start, nodes: Object.keys(d.flow.nodes) },
      rollout: { mode: d.rollout_mode ?? "full", approval_timeout_s: d.rollout_approval_timeout_s ?? 45 },
    }));
  }

  deployment(id: string) {
    const found = this.config.deployments.find((d) => d.customerId === id);
    if (!found) throw new ToolFailure("not_found", "No such deployment here.");
    return found.deployment;
  }

  async calls(customer: string | undefined, limit: number) {
    const ids = customer ? this.customers.filter((c) => c === customer) : this.customers;
    const { rows } = await this.pool.query(
      `select c.id, c.customer_id, c.channel, c.started_at, c.ended_at, c.trace_id,
              (select count(*)::int from transcript_turns t where t.call_id = c.id) as turns,
              coalesce((select json_agg(json_build_object('tool', a.tool, 'outcome', a.outcome)
                                        order by a.created_at)
                          from tool_audit_log a where a.call_id = c.id), '[]') as tools,
              coalesce((select json_agg(json_build_object('accepted', w.accepted,
                          'settled', w.settled, 'caller_gone', w.caller_gone))
                          from warm_transfers w where w.call_id = c.id), '[]') as transfers
         from calls c
        where c.customer_id = any($1)
        order by c.started_at desc
        limit $2`,
      [ids, Math.min(Math.max(limit, 1), 200)],
    );
    return rows.map((r) => ({
      call_id: r.id,
      customer_id: r.customer_id,
      channel: r.channel,
      started_at: r.started_at,
      duration_s: Math.round((r.ended_at - r.started_at) / 1000),
      turns: r.turns,
      outcome: callOutcome(r.tools, r.transfers),
      trace_id: r.trace_id,
    }));
  }

  async call(id: string) {
    const { rows: calls } = await this.pool.query(
      `select id, customer_id, channel, started_at, ended_at, trace_id from calls
        where id = $1 and customer_id = any($2)`,
      [id, this.customers],
    );
    const c = calls[0];
    if (!c) throw new ToolFailure("not_found", "No such call here.");
    const [turns, tools, transfers] = await Promise.all([
      this.pool.query(
        `select t.seq, t.role, t.interrupted, t.spoken_at,
                case when r.text is not null then r.text
                     when t.redacted then t.text end as text,
                case when r.text is not null then 'rules+presidio'
                     when t.redacted then 'rules' else 'withheld' end as redaction
           from transcript_turns t
           left join redacted_transcripts r on r.call_id = t.call_id and r.seq = t.seq
          where t.call_id = $1 order by t.seq`,
        [id],
      ),
      this.pool.query(
        `select tool, outcome, status_code, replayed, created_at, request
           from tool_audit_log where call_id = $1 order by created_at, id`,
        [id],
      ),
      this.pool.query(
        `select room, staff_answered, accepted, settled, caller_gone, created_at
           from warm_transfers where call_id = $1`,
        [id],
      ),
    ]);
    return {
      call_id: c.id,
      customer_id: c.customer_id,
      channel: c.channel,
      started_at: c.started_at,
      duration_s: Math.round((c.ended_at - c.started_at) / 1000),
      trace_id: c.trace_id,
      outcome: callOutcome(tools.rows, transfers.rows),
      transcript: turns.rows,
      tool_calls: tools.rows, // requests are stored redacted (D23)
      transfers: transfers.rows,
    };
  }

  /**
   * Staged-rollout writes (D46): open ones (assisted: pending; shadow: routed, not yet done),
   * or all, newest first. Only the summary leaves: the request with PHI as placeholders and
   * the slot's time; the stored request (which may hold a visit reason) never does.
   */
  async approvals(customer: string | undefined, which: "open" | "all") {
    const ids = customer ? this.customers.filter((c) => c === customer) : this.customers;
    const { rows } = await this.pool.query(
      `select id, customer_id, call_id, tool, mode, status, summary, decided_by, decided_at,
              reason, outcome, created_at
         from pending_writes
        where customer_id = any($1)
          and ($2 = 'all' or status in ('pending', 'routed'))
        order by created_at desc
        limit 200`,
      [ids, which],
    );
    return rows;
  }

  /**
   * approve or reject a pending assisted write (the held call then goes on), or mark a routed
   * shadow write done once a person has made it. A decision only moves a row out of its open
   * status, so two operators (or an operator and the timeout) can't both decide one write.
   */
  /**
   * The operator a token belongs to (D50): decisions need a person, not the dashboard's shared
   * admin token. Compared in constant time against every operator.
   */
  operator(token: string | undefined): string {
    const operators = this.config.operators ?? [];
    if (!operators.length) {
      throw new ToolFailure("tool_not_enabled", "No operators are set up (OPERATOR_TOKENS), so writes can't be decided here.");
    }
    const given = digest(token ?? "");
    const found = operators.find((o) => timingSafeEqual(digest(o.token), given));
    if (!token || !found) {
      throw new ToolFailure("unauthorized", "An operator token is needed to decide a write.");
    }
    return found.name;
  }

  async decide(id: string, decision: string, body: unknown, by: string) {
    const moves: Record<string, { from: string; to: string; mode: string }> = {
      approve: { from: "pending", to: "approved", mode: "assisted" },
      reject: { from: "pending", to: "rejected", mode: "assisted" },
      done: { from: "routed", to: "done", mode: "shadow" },
    };
    const move = moves[decision];
    if (!move) throw new ToolFailure("not_found", "Decisions are approve, reject and done.");
    const b = (typeof body === "object" && body !== null ? body : {}) as Record<string, unknown>;
    const reason = typeof b.reason === "string" && b.reason.trim() ? b.reason.trim() : null;
    if ((reason?.length ?? 0) > 300) {
      throw new ToolFailure("invalid_request", "reason is at most 300 characters.");
    }
    const { rows } = await this.pool.query(
      `update pending_writes set status = $3, decided_by = $4, decided_at = now(), reason = $5
        where id = $1 and customer_id = any($2) and status = $6 and mode = $7
        returning id, customer_id, call_id, tool, mode, status, summary, decided_by, decided_at,
                  reason, outcome, created_at`,
      [id, this.customers, move.to, by, reason, move.from, move.mode],
    );
    if (rows[0]) return rows[0];
    const { rows: found } = await this.pool.query<{ status: string; mode: string }>(
      "select status, mode from pending_writes where id = $1 and customer_id = any($2)",
      [id, this.customers],
    );
    const row = found[0];
    if (!row) throw new ToolFailure("not_found", "No such write here.");
    throw new ToolFailure(
      "invalid_request",
      `Can't ${decision} a ${row.mode} write that is ${row.status}.`,
    );
  }
}
