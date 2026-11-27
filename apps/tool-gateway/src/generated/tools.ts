/* Generated from packages/tool-schema/tools.schema.json by scripts/codegen.mjs. Do not edit. */

/**
 * This interface was referenced by `ToolContract`'s JSON-Schema
 * via the `definition` "Uuid".
 */
export type Uuid = string;
/**
 * This interface was referenced by `ToolContract`'s JSON-Schema
 * via the `definition` "VisitType".
 */
export type VisitType = "in_person" | "telehealth";
/**
 * Calendar date, YYYY-MM-DD.
 *
 * This interface was referenced by `ToolContract`'s JSON-Schema
 * via the `definition` "IsoDate".
 */
export type IsoDate = string;
/**
 * Unique per intended change. A retry with the same key returns the first result and never changes anything twice.
 *
 * This interface was referenced by `ToolContract`'s JSON-Schema
 * via the `definition` "IdempotencyKey".
 */
export type IdempotencyKey = string;
/**
 * This interface was referenced by `ToolContract`'s JSON-Schema
 * via the `definition` "ErrorCode".
 */
export type ErrorCode =
  | "invalid_request"
  | "unauthorized"
  | "tool_not_enabled"
  | "verification_required"
  | "verification_locked"
  | "not_found"
  | "slot_unavailable"
  | "outside_business_hours"
  | "slot_in_past"
  | "idempotency_key_reused"
  | "internal";

/**
 * Request and response bodies of the tool gateway's endpoints (POST /tools/{name}). Single source of truth: TypeScript types and Python models are generated from this file. Fields marked x-phi are never written to the audit log.
 */
export interface ToolContract {
  verify_caller?: VerifyCallerRequest;
  verify_caller_response?: VerifyCallerResponse;
  find_patient_appointments?: FindPatientAppointmentsRequest;
  find_patient_appointments_response?: FindPatientAppointmentsResponse;
  search_open_slots?: SearchOpenSlotsRequest;
  search_open_slots_response?: SearchOpenSlotsResponse;
  book_appointment?: BookAppointmentRequest;
  book_appointment_response?: BookAppointmentResponse;
  reschedule_appointment?: RescheduleAppointmentRequest;
  reschedule_appointment_response?: RescheduleAppointmentResponse;
  cancel_appointment?: CancelAppointmentRequest;
  cancel_appointment_response?: CancelAppointmentResponse;
  escalate_to_human?: EscalateToHumanRequest;
  escalate_to_human_response?: EscalateToHumanResponse;
  error?: ToolError;
}
/**
 * Check the caller's identity against the clinic's records. Ask for their full name and date of birth first; convert the date to YYYY-MM-DD. Call this before anything that touches their appointments.
 *
 * This interface was referenced by `ToolContract`'s JSON-Schema
 * via the `definition` "VerifyCallerRequest".
 */
export interface VerifyCallerRequest {
  /**
   * First and last name, as the caller spelled it.
   */
  full_name: string;
  /**
   * Calendar date, YYYY-MM-DD.
   */
  date_of_birth: string;
}
/**
 * This interface was referenced by `ToolContract`'s JSON-Schema
 * via the `definition` "VerifyCallerResponse".
 */
export interface VerifyCallerResponse {
  verified: boolean;
  /**
   * 0 means verification is locked for this call; offer a transfer.
   */
  attempts_remaining: number;
}
/**
 * List the verified caller's upcoming booked appointments.
 *
 * This interface was referenced by `ToolContract`'s JSON-Schema
 * via the `definition` "FindPatientAppointmentsRequest".
 */
export interface FindPatientAppointmentsRequest {}
/**
 * This interface was referenced by `ToolContract`'s JSON-Schema
 * via the `definition` "FindPatientAppointmentsResponse".
 */
export interface FindPatientAppointmentsResponse {
  appointments: Appointment[];
}
/**
 * This interface was referenced by `ToolContract`'s JSON-Schema
 * via the `definition` "Appointment".
 */
export interface Appointment {
  appointment_id: Uuid;
  starts_at: string;
  ends_at: string;
  provider_name: string;
  visit_type: VisitType;
}
/**
 * Find open appointment times within business hours. Offer the caller two or three of them.
 *
 * This interface was referenced by `ToolContract`'s JSON-Schema
 * via the `definition` "SearchOpenSlotsRequest".
 */
export interface SearchOpenSlotsRequest {
  date_from: IsoDate;
  /**
   * Calendar date, YYYY-MM-DD.
   */
  date_to?: string;
  /**
   * Doctor's name or part of it, e.g. Okafor.
   */
  provider_name?: string;
  visit_type?: VisitType;
  /**
   * morning before 12:00, afternoon 12:00-17:00, evening after 17:00 (clinic time).
   */
  part_of_day?: "morning" | "afternoon" | "evening";
  limit?: number;
}
/**
 * This interface was referenced by `ToolContract`'s JSON-Schema
 * via the `definition` "SearchOpenSlotsResponse".
 */
export interface SearchOpenSlotsResponse {
  slots: Slot[];
}
/**
 * This interface was referenced by `ToolContract`'s JSON-Schema
 * via the `definition` "Slot".
 */
export interface Slot {
  slot_id: Uuid;
  /**
   * ISO 8601 with the clinic's UTC offset.
   */
  starts_at: string;
  ends_at: string;
  provider_name: string;
  visit_type: VisitType;
}
/**
 * Book an open slot for the verified caller, after reading the details back and getting a yes.
 *
 * This interface was referenced by `ToolContract`'s JSON-Schema
 * via the `definition` "BookAppointmentRequest".
 */
export interface BookAppointmentRequest {
  slot_id: Uuid;
  /**
   * Visit reason in the caller's words, if they gave one.
   */
  reason?: string;
  idempotency_key: IdempotencyKey;
}
/**
 * This interface was referenced by `ToolContract`'s JSON-Schema
 * via the `definition` "BookAppointmentResponse".
 */
export interface BookAppointmentResponse {
  appointment: Appointment;
}
/**
 * Move one of the verified caller's appointments to another open slot, after a read-back and a yes.
 *
 * This interface was referenced by `ToolContract`'s JSON-Schema
 * via the `definition` "RescheduleAppointmentRequest".
 */
export interface RescheduleAppointmentRequest {
  appointment_id: Uuid;
  new_slot_id: Uuid;
  idempotency_key: IdempotencyKey;
}
/**
 * This interface was referenced by `ToolContract`'s JSON-Schema
 * via the `definition` "RescheduleAppointmentResponse".
 */
export interface RescheduleAppointmentResponse {
  appointment: Appointment;
  cancelled_appointment_id: Uuid;
}
/**
 * Cancel one of the verified caller's upcoming appointments, after they confirm which one.
 *
 * This interface was referenced by `ToolContract`'s JSON-Schema
 * via the `definition` "CancelAppointmentRequest".
 */
export interface CancelAppointmentRequest {
  appointment_id: Uuid;
  idempotency_key: IdempotencyKey;
}
/**
 * This interface was referenced by `ToolContract`'s JSON-Schema
 * via the `definition` "CancelAppointmentResponse".
 */
export interface CancelAppointmentResponse {
  cancelled_appointment_id: Uuid;
  starts_at: string;
}
/**
 * Hand the call to the front desk: the caller asked for a person, verification failed, it's an emergency, or you can't help.
 *
 * This interface was referenced by `ToolContract`'s JSON-Schema
 * via the `definition` "EscalateToHumanRequest".
 */
export interface EscalateToHumanRequest {
  reason: "caller_requested" | "verification_failed" | "emergency" | "cannot_help" | "other";
  /**
   * One sentence for the staff member about what the caller needs. No names, dates of birth or phone numbers.
   */
  summary?: string;
}
/**
 * This interface was referenced by `ToolContract`'s JSON-Schema
 * via the `definition` "EscalateToHumanResponse".
 */
export interface EscalateToHumanResponse {
  handoff_number: string;
  handoff_message: string;
}
/**
 * Body of every non-2xx response.
 *
 * This interface was referenced by `ToolContract`'s JSON-Schema
 * via the `definition` "ToolError".
 */
export interface ToolError {
  error: ErrorCode;
  /**
   * Safe to paraphrase to the caller; never contains PHI.
   */
  message: string;
  /**
   * Other open slots, with slot_unavailable.
   */
  alternatives?: Slot[];
}
