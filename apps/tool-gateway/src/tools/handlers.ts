/**
 * The seven tools. Each runs inside the caller's transaction (see ToolsService) and returns its
 * response body, or throws a ToolFailure. Rules live here, in code, not in the prompt:
 * - Patient identity comes only from the call's verified session, never from the request.
 * - Slots must be in the future, inside business hours, and not on a holiday.
 * - Postgres's partial unique index decides double-booking races; we translate the loser.
 * - Natural-key idempotency: a change already made by this verified patient in this call is
 *   success, even when the LLM retries it under a new idempotency key (D23).
 */
import { createHash } from "node:crypto";
import type { PoolClient } from "pg";
import type { Deployment } from "../generated/deployment.js";
import type * as T from "../generated/tools.js";
import { ToolFailure } from "../errors.js";
import { isoInZone, withinBusinessHours } from "../hours.js";
import type { ToolName } from "../contract.js";
import { KNOWLEDGE_HANDLERS } from "./knowledge.js";
import { PREFETCH_HANDLERS } from "./prefetch.js";
import { lockToVerified, subjectRef } from "./subject.js";
import { TICKETING_HANDLERS } from "./ticketing.js";

export interface ToolContext {
  db: PoolClient;
  deployment: Deployment;
  customerId: string;
  callId: string;
  now: Date;
  /** Set by ToolsService from call_sessions before the handler runs. */
  patientId: string | null;
  employeeId: string | null;
  /** Filled in by handlers for the audit row. */
  audit: {
    patientId?: string | null;
    employeeId?: string | null;
    appointmentId?: string;
    replayed?: boolean;
  };
}

/** Whom this call has verified as, per kind (call_sessions). */
export interface Subjects {
  patient: string | null;
  employee: string | null;
}

export type Handler = (ctx: ToolContext, req: never) => Promise<unknown>;

const UNIQUE_VIOLATION = "23505";
const ALTERNATIVES = 3;
const SEARCH_SCAN = 200; // rows read before business-hours filtering
const DEFAULT_DAYS = 7;
const MAX_DAYS = 31;

const normalizeName = (s: string) =>
  s.normalize("NFKD").replace(/[̀-ͯ]/g, "").toLowerCase().replace(/[^a-z]/g, "");

interface SlotRow {
  slot_id: string;
  starts_at: Date;
  ends_at: Date;
  provider_name: string;
  visit_type: T.VisitType;
}

function slotOut(row: SlotRow, tz: string): T.Slot {
  return {
    slot_id: row.slot_id,
    starts_at: isoInZone(row.starts_at, tz),
    ends_at: isoInZone(row.ends_at, tz),
    provider_name: row.provider_name,
    visit_type: row.visit_type,
  };
}

function appointmentOut(id: string, row: SlotRow, tz: string): T.Appointment {
  const { slot_id: _, ...rest } = slotOut(row, tz);
  return { appointment_id: id, ...rest };
}

function addDays(isoDate: string, days: number): string {
  const d = new Date(`${isoDate}T00:00:00Z`);
  d.setUTCDate(d.getUTCDate() + days);
  return d.toISOString().slice(0, 10);
}

async function openSlots(
  ctx: ToolContext,
  q: {
    from: string;
    to: string;
    provider?: string;
    visitType?: T.VisitType;
    partOfDay?: T.SearchOpenSlotsRequest["part_of_day"];
    limit: number;
    excludeSlot?: string;
  },
): Promise<T.Slot[]> {
  const hours = ctx.deployment.business_hours;
  const tz = hours.timezone;
  const { rows } = await ctx.db.query<SlotRow>(
    `select s.id as slot_id, s.starts_at, s.ends_at, p.full_name as provider_name, s.visit_type
       from appointment_slots s
       join providers p on p.id = s.provider_id
      where s.customer_id = $1
        and s.starts_at >= ($2::date)::timestamp at time zone $4
        and s.starts_at < ($3::date + 1)::timestamp at time zone $4
        and s.starts_at > $5
        and ($6::text is null or p.full_name ilike '%' || $6 || '%' escape '\\')
        and ($7::text is null or s.visit_type = $7)
        and ($8::text is null or case
              when extract(hour from s.starts_at at time zone $4) < 12 then 'morning'
              when extract(hour from s.starts_at at time zone $4) < 17 then 'afternoon'
              else 'evening' end = $8)
        and ($9::uuid is null or s.id <> $9)
        and not exists (select 1 from appointments a
                         where a.slot_id = s.id and a.status = 'booked')
      order by s.starts_at, p.full_name
      limit ${SEARCH_SCAN}`,
    [
      ctx.customerId,
      q.from,
      q.to,
      tz,
      ctx.now,
      q.provider?.replace(/[%_\\]/g, "\\$&") ?? null, // a literal match, never a wildcard
      q.visitType ?? null,
      q.partOfDay ?? null,
      q.excludeSlot ?? null,
    ],
  );
  return rows
    .filter((r) => withinBusinessHours(r.starts_at, r.ends_at, hours))
    .slice(0, q.limit)
    .map((r) => slotOut(r, tz));
}

/** A slot that may be booked right now, or the reason it may not. */
async function bookableSlot(ctx: ToolContext, slotId: string): Promise<SlotRow> {
  const { rows } = await ctx.db.query<SlotRow>(
    `select s.id as slot_id, s.starts_at, s.ends_at, p.full_name as provider_name, s.visit_type
       from appointment_slots s join providers p on p.id = s.provider_id
      where s.id = $1 and s.customer_id = $2`,
    [slotId, ctx.customerId],
  );
  const slot = rows[0];
  if (!slot) throw new ToolFailure("not_found", "That appointment time doesn't exist.");
  if (slot.starts_at <= ctx.now) {
    throw new ToolFailure("slot_in_past", "That appointment time has already passed.");
  }
  if (!withinBusinessHours(slot.starts_at, slot.ends_at, ctx.deployment.business_hours)) {
    throw new ToolFailure(
      "outside_business_hours",
      "The clinic is closed at that time (outside opening hours or a holiday).",
    );
  }
  return slot;
}

async function alternativesFor(ctx: ToolContext, slot: SlotRow): Promise<T.Slot[]> {
  const from = isoInZone(slot.starts_at, ctx.deployment.business_hours.timezone).slice(0, 10);
  return openSlots(ctx, {
    from,
    to: addDays(from, DEFAULT_DAYS),
    limit: ALTERNATIVES,
    excludeSlot: slot.slot_id,
  });
}

/**
 * Insert a booking; the partial unique index makes the second of two racing inserts fail.
 *
 * If the slot's live booking is this patient's, made in this call (and, for a reschedule, made
 * from the same appointment), it's our own earlier attempt: return it, don't refuse it.
 */
async function insertBooking(
  ctx: ToolContext,
  slot: SlotRow,
  reason: string | null,
  rescheduledFrom: string | null = null,
): Promise<string> {
  await ctx.db.query("savepoint book");
  try {
    const { rows } = await ctx.db.query<{ id: string }>(
      `insert into appointments
         (customer_id, patient_id, slot_id, status, reason, booked_via, booked_call_id,
          rescheduled_from)
       values ($1, $2, $3, 'booked', $4, 'phone_agent', $5, $6) returning id`,
      [ctx.customerId, ctx.patientId, slot.slot_id, reason, ctx.callId, rescheduledFrom],
    );
    await ctx.db.query("release savepoint book");
    return rows[0]!.id;
  } catch (e) {
    if ((e as { code?: string }).code !== UNIQUE_VIOLATION) throw e;
    await ctx.db.query("rollback to savepoint book");
    const mine = await ownEarlierBooking(ctx, slot.slot_id, rescheduledFrom);
    if (mine) {
      ctx.audit.replayed = true;
      return mine;
    }
    throw new ToolFailure(
      "slot_unavailable",
      "That time was just taken.",
      await alternativesFor(ctx, slot),
    );
  }
}

/** The slot's live booking, if this verified patient made it in this call (else null). */
async function ownEarlierBooking(
  ctx: ToolContext,
  slotId: string,
  rescheduledFrom: string | null,
): Promise<string | null> {
  const { rows } = await ctx.db.query<{ id: string }>(
    `select id from appointments
      where slot_id = $1 and customer_id = $2 and status = 'booked'
        and patient_id = $3 and booked_call_id = $4
        and ($5::uuid is null or rescheduled_from = $5)`,
    [slotId, ctx.customerId, ctx.patientId, ctx.callId, rescheduledFrom],
  );
  return rows[0]?.id ?? null;
}

/** This patient's appointment, cancelled in this call: by a cancel, or by a reschedule. */
async function cancelledInThisCall(ctx: ToolContext, id: string) {
  const { rows } = await ctx.db.query<{
    starts_at: Date;
    replaced_by: string | null;
    replacement_slot: string | null;
  }>(
    `select s.starts_at, r.id as replaced_by, r.slot_id as replacement_slot
       from appointments a
       join appointment_slots s on s.id = a.slot_id
       left join appointments r on r.rescheduled_from = a.id and r.status = 'booked'
      where a.id = $1 and a.customer_id = $2 and a.patient_id = $3
        and a.status = 'cancelled' and a.cancelled_call_id = $4`,
    [id, ctx.customerId, ctx.patientId, ctx.callId],
  );
  return rows[0] ?? null;
}

async function ownAppointment(ctx: ToolContext, id: string) {
  const { rows } = await ctx.db.query<SlotRow & { id: string; reason: string | null }>(
    `select a.id, a.reason, s.id as slot_id, s.starts_at, s.ends_at,
            p.full_name as provider_name, s.visit_type
       from appointments a
       join appointment_slots s on s.id = a.slot_id
       join providers p on p.id = s.provider_id
      where a.id = $1 and a.customer_id = $2 and a.patient_id = $3 and a.status = 'booked'
      for update of a`,
    [id, ctx.customerId, ctx.patientId],
  );
  // Someone else's appointment looks exactly like a missing one.
  const appt = rows[0];
  if (!appt) throw new ToolFailure("not_found", "I couldn't find that appointment for you.");
  if (appt.starts_at <= ctx.now) {
    throw new ToolFailure("slot_in_past", "That appointment has already happened.");
  }
  return appt;
}

const SCHEDULING_HANDLERS = {
  async verify_caller(ctx, req: T.VerifyCallerRequest): Promise<T.VerifyCallerResponse> {
    const max = ctx.deployment.verification.max_attempts;
    await ctx.db.query(
      `insert into call_sessions (call_id, customer_id) values ($1, $2)
       on conflict (call_id) do nothing`,
      [ctx.callId, ctx.customerId],
    );
    const { rows } = await ctx.db.query<{
      verification_attempts: number;
      customer_id: string;
      verified_patient_id: string | null;
    }>(
      `select verification_attempts, customer_id, verified_patient_id
         from call_sessions where call_id = $1 for update`,
      [ctx.callId],
    );
    const session = rows[0]!;
    if (session.customer_id !== ctx.customerId) {
      throw new ToolFailure("invalid_request", "This call belongs to another deployment.");
    }
    if (session.verification_attempts >= max) {
      throw new ToolFailure(
        "verification_locked",
        "Too many attempts; I can't verify you on this call. Offer a transfer.",
      );
    }
    const words = req.full_name.trim().split(/\s+/);
    const first = normalizeName(words[0] ?? "");
    const last = normalizeName(words.at(-1) ?? "");
    const match =
      words.length >= 2 && first && last
        ? await ctx.db.query<{ id: string }>(
            `select id from patients
              where customer_id = $1 and date_of_birth = $2
                and regexp_replace(lower(last_name), '[^a-z]', '', 'g') = $3
                and regexp_replace(lower(first_name), '[^a-z]', '', 'g') = $4
              limit 2`,
            [ctx.customerId, req.date_of_birth, last, first],
          )
        : { rows: [] };
    const matched = match.rows.length === 1 ? match.rows[0]!.id : null;
    // One verified person per call (D43): after that, only the same person can verify again.
    lockToVerified(session.verified_patient_id, matched);
    if (matched) {
      const patientId = matched;
      await ctx.db.query(
        `update call_sessions set verified_patient_id = $2, verified_at = $3, updated_at = $3
          where call_id = $1`,
        [ctx.callId, patientId, ctx.now],
      );
      ctx.audit.patientId = patientId;
      return {
        verified: true,
        attempts_remaining: max - session.verification_attempts,
        subject_ref: subjectRef(ctx.callId, patientId),
      };
    }
    // No match, or two patients with the same name and birthday: never guess.
    const used = session.verification_attempts + 1;
    await ctx.db.query(
      `update call_sessions set verification_attempts = $2, verified_patient_id = null,
              verified_at = null, updated_at = $3 where call_id = $1`,
      [ctx.callId, used, ctx.now],
    );
    return { verified: false, attempts_remaining: Math.max(0, max - used) };
  },

  async find_patient_appointments(ctx): Promise<T.FindPatientAppointmentsResponse> {
    const { rows } = await ctx.db.query<SlotRow & { id: string }>(
      `select a.id, s.id as slot_id, s.starts_at, s.ends_at, p.full_name as provider_name,
              s.visit_type
         from appointments a
         join appointment_slots s on s.id = a.slot_id
         join providers p on p.id = s.provider_id
        where a.customer_id = $1 and a.patient_id = $2 and a.status = 'booked'
          and s.starts_at > $3
        order by s.starts_at limit 20`,
      [ctx.customerId, ctx.patientId, ctx.now],
    );
    const tz = ctx.deployment.business_hours.timezone;
    return { appointments: rows.map((r) => appointmentOut(r.id, r, tz)) };
  },

  async search_open_slots(ctx, req: T.SearchOpenSlotsRequest): Promise<T.SearchOpenSlotsResponse> {
    const to = req.date_to ?? addDays(req.date_from, DEFAULT_DAYS);
    if (to < req.date_from || to > addDays(req.date_from, MAX_DAYS)) {
      throw new ToolFailure(
        "invalid_request",
        `date_to must be on or after date_from and at most ${MAX_DAYS} days later.`,
      );
    }
    const slots = await openSlots(ctx, {
      from: req.date_from,
      to,
      provider: req.provider_name,
      visitType: req.visit_type,
      partOfDay: req.part_of_day,
      limit: req.limit ?? 5,
    });
    return { slots };
  },

  async book_appointment(ctx, req: T.BookAppointmentRequest): Promise<T.BookAppointmentResponse> {
    const slot = await bookableSlot(ctx, req.slot_id);
    const id = await insertBooking(ctx, slot, req.reason ?? null);
    ctx.audit.appointmentId = id;
    return { appointment: appointmentOut(id, slot, ctx.deployment.business_hours.timezone) };
  },

  async reschedule_appointment(
    ctx,
    req: T.RescheduleAppointmentRequest,
  ): Promise<T.RescheduleAppointmentResponse> {
    const done = await cancelledInThisCall(ctx, req.appointment_id);
    if (done?.replaced_by && done.replacement_slot === req.new_slot_id) {
      // Already moved there in this call (a retry under a new key): report the same move.
      const { rows } = await ctx.db.query<SlotRow>(
        `select s.id as slot_id, s.starts_at, s.ends_at, p.full_name as provider_name,
                s.visit_type
           from appointment_slots s join providers p on p.id = s.provider_id where s.id = $1`,
        [req.new_slot_id],
      );
      ctx.audit.appointmentId = done.replaced_by;
      ctx.audit.replayed = true;
      return {
        appointment: appointmentOut(
          done.replaced_by,
          rows[0]!,
          ctx.deployment.business_hours.timezone,
        ),
        cancelled_appointment_id: req.appointment_id,
      };
    }
    const old = await ownAppointment(ctx, req.appointment_id);
    const slot = await bookableSlot(ctx, req.new_slot_id);
    if (slot.slot_id === old.slot_id) {
      throw new ToolFailure("invalid_request", "That's the time the appointment already has.");
    }
    await ctx.db.query(
      `update appointments set status = 'cancelled', cancelled_at = $2, updated_at = $2,
              cancelled_call_id = $3
        where id = $1`,
      [old.id, ctx.now, ctx.callId],
    );
    const id = await insertBooking(ctx, slot, old.reason, old.id);
    ctx.audit.appointmentId = id;
    return {
      appointment: appointmentOut(id, slot, ctx.deployment.business_hours.timezone),
      cancelled_appointment_id: old.id,
    };
  },

  async cancel_appointment(
    ctx,
    req: T.CancelAppointmentRequest,
  ): Promise<T.CancelAppointmentResponse> {
    const done = await cancelledInThisCall(ctx, req.appointment_id);
    if (done && !done.replaced_by) {
      // Already cancelled in this call (a retry under a new key): same answer, nothing changes.
      ctx.audit.appointmentId = req.appointment_id;
      ctx.audit.replayed = true;
      return {
        cancelled_appointment_id: req.appointment_id,
        starts_at: isoInZone(done.starts_at, ctx.deployment.business_hours.timezone),
      };
    }
    const appt = await ownAppointment(ctx, req.appointment_id);
    await ctx.db.query(
      `update appointments set status = 'cancelled', cancelled_at = $2, updated_at = $2,
              cancelled_call_id = $3
        where id = $1`,
      [appt.id, ctx.now, ctx.callId],
    );
    ctx.audit.appointmentId = appt.id;
    return {
      cancelled_appointment_id: appt.id,
      starts_at: isoInZone(appt.starts_at, ctx.deployment.business_hours.timezone),
    };
  },

  async escalate_to_human(ctx): Promise<T.EscalateToHumanResponse> {
    const e = ctx.deployment.escalation;
    return { handoff_number: e.handoff_number, handoff_message: e.handoff_message };
  },
} satisfies Record<string, Handler>;

/** Every tool the gateway has. A deployment enables a subset (tools.enabled). */
export const HANDLERS: Record<ToolName, Handler> = {
  ...SCHEDULING_HANDLERS,
  ...TICKETING_HANDLERS,
  ...KNOWLEDGE_HANDLERS,
  ...PREFETCH_HANDLERS,
};

/** Stable hash of a request without its idempotency key: a reused key must carry the same body. */
export function requestHash(tool: string, body: Record<string, unknown>): string {
  const { idempotency_key: _, ...rest } = body;
  const canonical = JSON.stringify(
    Object.keys(rest)
      .sort()
      .map((k) => [k, rest[k]]),
  );
  return createHash("sha256").update(`${tool}\n${canonical}`).digest("hex");
}
