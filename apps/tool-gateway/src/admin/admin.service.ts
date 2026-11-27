/**
 * Read-only views for the operator dashboard (D30). Transcripts only ever leave redacted:
 * after both passes (redacted_transcripts, D28) when available, else after the rule pass
 * (transcript_turns.redacted), and never raw text: an unredacted turn comes back withheld.
 */
import { Inject, Injectable } from "@nestjs/common";
import type { Pool } from "pg";
import { CATALOG, type ToolName } from "../contract.js";
import type { GatewayConfig } from "../config.js";
import { ToolFailure } from "../errors.js";
import { CONFIG, POOL } from "../tokens.js";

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
      flow: d.flow
        ? { kind: "yaml", start: d.flow.start, nodes: Object.keys(d.flow.nodes) }
        : { kind: "built-in scheduling graph" },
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
}
