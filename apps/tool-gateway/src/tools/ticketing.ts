/**
 * Ticketing tools (D26): verify an employee, open a ticket, look tickets up, request a password
 * reset. Generic capabilities a deployment enables, like the scheduling tools; the same rules:
 * - The employee comes only from the call's verified session, never from the request.
 * - Changes take an idempotency key, and are also recognised by what they did in this call
 *   (natural key: same call, same employee, same category and summary / same system).
 * - Someone else's ticket looks exactly like a missing one.
 */
import type * as T from "../generated/tools.js";
import { ToolFailure } from "../errors.js";
import type { Handler, ToolContext } from "./handlers.js";
import { lockToVerified, subjectRef } from "./subject.js";

const OPEN_STATUSES = ["open", "in_progress", "waiting_on_user"];
const LIST_LIMIT = 5;

interface TicketRow {
  ticket_number: string;
  category: T.TicketCategory;
  priority: T.Ticket["priority"];
  status: T.Ticket["status"];
  created_at: Date;
}

const ticketOut = (r: TicketRow): T.Ticket => ({
  ticket_number: r.ticket_number,
  category: r.category,
  priority: r.priority,
  status: r.status,
  created_at: r.created_at.toISOString(),
});

const TICKET_COLUMNS = "ticket_number, category, priority, status, created_at";

/** "inc 4211", "INC4211", "inc-004211" -> "INC-004211". */
export function normalizeTicketNumber(raw: string): string {
  const m = /^([A-Za-z]{2,5})-?([0-9]{4,8})$/.exec(raw.trim());
  if (!m) return raw.trim().toUpperCase();
  return `${m[1]!.toUpperCase()}-${m[2]!.padStart(6, "0")}`;
}

function employee(ctx: ToolContext): string {
  if (!ctx.employeeId) throw new ToolFailure("verification_required", "Verify the employee first.");
  return ctx.employeeId;
}

export const TICKETING_HANDLERS = {
  async verify_employee(ctx: ToolContext, req: T.VerifyEmployeeRequest): Promise<T.VerifyEmployeeResponse> {
    const max = ctx.deployment.verification.max_attempts;
    const { rows } = await ctx.db.query<{ verification_attempts: number; verified_employee_id: string | null }>(
      "select verification_attempts, verified_employee_id from call_sessions where call_id = $1 for update",
      [ctx.callId],
    );
    const used = rows[0]?.verification_attempts ?? 0;
    if (used >= max) {
      throw new ToolFailure(
        "verification_locked",
        "Too many attempts; I can't verify you on this call. Offer a transfer.",
      );
    }
    const match = await ctx.db.query<{ id: string }>(
      `select id from employees
        where customer_id = $1 and upper(employee_number) = upper($2)
          and right(phone_e164, 4) = $3
        limit 2`,
      [ctx.customerId, req.employee_id.trim(), req.phone_last4],
    );
    const matched = match.rows.length === 1 ? match.rows[0]!.id : null;
    lockToVerified(rows[0]?.verified_employee_id ?? null, matched); // one person per call (D43)
    if (matched) {
      const id = matched;
      await ctx.db.query(
        `update call_sessions set verified_employee_id = $2, verified_at = $3, updated_at = $3
          where call_id = $1`,
        [ctx.callId, id, ctx.now],
      );
      ctx.audit.employeeId = id;
      return { verified: true, attempts_remaining: max - used, subject_ref: subjectRef(ctx.callId, id) };
    }
    await ctx.db.query(
      `update call_sessions set verification_attempts = $2, verified_employee_id = null,
              updated_at = $3 where call_id = $1`,
      [ctx.callId, used + 1, ctx.now],
    );
    return { verified: false, attempts_remaining: Math.max(0, max - used - 1) };
  },

  async create_ticket(ctx: ToolContext, req: T.CreateTicketRequest): Promise<T.CreateTicketResponse> {
    const who = employee(ctx);
    const summary = req.summary.trim();
    // Natural key: the same problem reported again in this call is the same ticket.
    const earlier = await ctx.db.query<TicketRow>(
      `select ${TICKET_COLUMNS} from tickets
        where customer_id = $1 and employee_id = $2 and created_call_id = $3
          and category = $4 and lower(summary) = lower($5)
        limit 1`,
      [ctx.customerId, who, ctx.callId, req.category, summary],
    );
    if (earlier.rows[0]) {
      ctx.audit.replayed = true;
      return { ticket: ticketOut(earlier.rows[0]) };
    }
    const { rows } = await ctx.db.query<TicketRow>(
      `insert into tickets (customer_id, employee_id, category, priority, summary, created_call_id)
       values ($1, $2, $3, $4, $5, $6) returning ${TICKET_COLUMNS}`,
      [ctx.customerId, who, req.category, req.priority ?? "normal", summary, ctx.callId],
    );
    return { ticket: ticketOut(rows[0]!) };
  },

  async get_ticket_status(ctx: ToolContext, req: T.GetTicketStatusRequest): Promise<T.GetTicketStatusResponse> {
    const who = employee(ctx);
    if (req.ticket_number) {
      const { rows } = await ctx.db.query<TicketRow>(
        `select ${TICKET_COLUMNS} from tickets
          where customer_id = $1 and employee_id = $2 and ticket_number = $3`,
        [ctx.customerId, who, normalizeTicketNumber(req.ticket_number)],
      );
      if (!rows[0]) throw new ToolFailure("not_found", "I couldn't find that ticket for you.");
      return { tickets: rows.map(ticketOut) };
    }
    const { rows } = await ctx.db.query<TicketRow>(
      `select ${TICKET_COLUMNS} from tickets
        where customer_id = $1 and employee_id = $2 and status = any($3)
        order by created_at desc limit ${LIST_LIMIT}`,
      [ctx.customerId, who, OPEN_STATUSES],
    );
    return { tickets: rows.map(ticketOut) };
  },

  async request_password_reset(
    ctx: ToolContext,
    req: T.RequestPasswordResetRequest,
  ): Promise<T.RequestPasswordResetResponse> {
    const who = employee(ctx);
    const delivery = "a text message to the phone number on file";
    const earlier = await ctx.db.query<{ id: string }>(
      `select id from password_reset_requests
        where customer_id = $1 and employee_id = $2 and created_call_id = $3
          and system = $4 and status = 'pending' limit 1`,
      [ctx.customerId, who, ctx.callId, req.system],
    );
    if (earlier.rows[0]) {
      ctx.audit.replayed = true;
      return { request_id: earlier.rows[0].id, status: "pending", delivery };
    }
    const { rows } = await ctx.db.query<{ id: string }>(
      `insert into password_reset_requests (customer_id, employee_id, system, created_call_id)
       values ($1, $2, $3, $4) returning id`,
      [ctx.customerId, who, req.system, ctx.callId],
    );
    return { request_id: rows[0]!.id, status: "pending", delivery };
  },
} satisfies Record<string, Handler>;
