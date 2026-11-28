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
  | "wrong_deployment"
  | "verification_required"
  | "verification_locked"
  | "already_verified"
  | "not_found"
  | "slot_unavailable"
  | "outside_business_hours"
  | "slot_in_past"
  | "idempotency_key_reused"
  | "routed_to_human"
  | "write_rejected"
  | "approval_timeout"
  | "internal";
/**
 * This interface was referenced by `ToolContract`'s JSON-Schema
 * via the `definition` "TicketCategory".
 */
export type TicketCategory = "vpn" | "password" | "wifi" | "email" | "hardware" | "software" | "access" | "other";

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
  verify_employee?: VerifyEmployeeRequest;
  verify_employee_response?: VerifyEmployeeResponse;
  create_ticket?: CreateTicketRequest;
  create_ticket_response?: CreateTicketResponse;
  get_ticket_status?: GetTicketStatusRequest;
  get_ticket_status_response?: GetTicketStatusResponse;
  request_password_reset?: RequestPasswordResetRequest;
  request_password_reset_response?: RequestPasswordResetResponse;
  search_knowledge?: SearchKnowledgeRequest;
  search_knowledge_response?: SearchKnowledgeResponse;
  lookup_caller?: LookupCallerRequest;
  lookup_caller_response?: LookupCallerResponse;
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
  /**
   * On success: an opaque reference to whom this call verified as, unique to the call. Matches lookup_caller's subject_ref when the caller's number led to the same record (D41).
   */
  subject_ref?: string;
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
 * Body of every response but a 200 (202: a write routed to a person in shadow mode, D46).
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
/**
 * Check the caller is an employee. Ask for their employee ID and the last four digits of the phone number on file, read them back, then call this.
 *
 * This interface was referenced by `ToolContract`'s JSON-Schema
 * via the `definition` "VerifyEmployeeRequest".
 */
export interface VerifyEmployeeRequest {
  /**
   * As printed on their badge, e.g. E10234.
   */
  employee_id: string;
  phone_last4: string;
}
/**
 * This interface was referenced by `ToolContract`'s JSON-Schema
 * via the `definition` "VerifyEmployeeResponse".
 */
export interface VerifyEmployeeResponse {
  verified: boolean;
  /**
   * 0 means verification is locked for this call; offer a transfer.
   */
  attempts_remaining: number;
  /**
   * On success: an opaque reference to whom this call verified as, unique to the call. Matches lookup_caller's subject_ref when the caller's number led to the same record (D41).
   */
  subject_ref?: string;
}
/**
 * Open a support ticket for the verified employee, after reading the problem back and getting a yes.
 *
 * This interface was referenced by `ToolContract`'s JSON-Schema
 * via the `definition` "CreateTicketRequest".
 */
export interface CreateTicketRequest {
  category: TicketCategory;
  /**
   * The problem in the caller's words: what, since when, what they tried.
   */
  summary: string;
  /**
   * high only if they can't work at all.
   */
  priority?: "low" | "normal" | "high";
  idempotency_key: IdempotencyKey;
}
/**
 * This interface was referenced by `ToolContract`'s JSON-Schema
 * via the `definition` "CreateTicketResponse".
 */
export interface CreateTicketResponse {
  ticket: Ticket;
}
/**
 * This interface was referenced by `ToolContract`'s JSON-Schema
 * via the `definition` "Ticket".
 */
export interface Ticket {
  /**
   * Human-readable, e.g. INC-004211. Fine to read aloud.
   */
  ticket_number: string;
  category: TicketCategory;
  priority: "low" | "normal" | "high";
  status: "open" | "in_progress" | "waiting_on_user" | "resolved" | "closed";
  created_at: string;
}
/**
 * Look up the verified employee's tickets: one by number, or their open ones.
 *
 * This interface was referenced by `ToolContract`'s JSON-Schema
 * via the `definition` "GetTicketStatusRequest".
 */
export interface GetTicketStatusRequest {
  /**
   * If they gave one, e.g. INC-004211.
   */
  ticket_number?: string;
}
/**
 * This interface was referenced by `ToolContract`'s JSON-Schema
 * via the `definition` "GetTicketStatusResponse".
 */
export interface GetTicketStatusResponse {
  tickets: Ticket[];
}
/**
 * Request a password reset for the verified employee. The reset link goes to their phone on file; never read or set a password on the call.
 *
 * This interface was referenced by `ToolContract`'s JSON-Schema
 * via the `definition` "RequestPasswordResetRequest".
 */
export interface RequestPasswordResetRequest {
  system: "sso" | "email" | "vpn" | "laptop";
  idempotency_key: IdempotencyKey;
}
/**
 * This interface was referenced by `ToolContract`'s JSON-Schema
 * via the `definition` "RequestPasswordResetResponse".
 */
export interface RequestPasswordResetResponse {
  request_id: Uuid;
  status: "pending";
  /**
   * Where the link goes, safe to say, e.g. "a text to your phone ending in the digits you gave".
   */
  delivery: string;
}
/**
 * Search this deployment's knowledge documents (policies, FAQs) for passages that answer the caller's question. Use it for any question about the business, then answer only from what it returns.
 *
 * This interface was referenced by `ToolContract`'s JSON-Schema
 * via the `definition` "SearchKnowledgeRequest".
 */
export interface SearchKnowledgeRequest {
  /**
   * The caller's question, in a few words, without names or other personal details.
   */
  query: string;
  /**
   * Set by the runtime from query (local model); never by the LLM.
   *
   * @minItems 384
   * @maxItems 384
   */
  query_embedding: [
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number,
    number
  ];
  /**
   * The model that made query_embedding; only chunks embedded by the same model are searched.
   */
  embedding_model: string;
  top_k?: number;
}
/**
 * This interface was referenced by `ToolContract`'s JSON-Schema
 * via the `definition` "SearchKnowledgeResponse".
 */
export interface SearchKnowledgeResponse {
  chunks: KnowledgeChunk[];
}
/**
 * This interface was referenced by `ToolContract`'s JSON-Schema
 * via the `definition` "KnowledgeChunk".
 */
export interface KnowledgeChunk {
  /**
   * Stable id, <customer>/<doc_id>@v<version>#<slug>; cited in the transcript.
   */
  chunk_id: string;
  doc_id: string;
  doc_version: number;
  section: string;
  text: string;
  /**
   * Cosine similarity, 1 is identical.
   */
  score: number;
}
/**
 * Called by the runtime at call start, never by the LLM: look up the calling number, read-only. Never verifies anyone (D41).
 *
 * This interface was referenced by `ToolContract`'s JSON-Schema
 * via the `definition` "LookupCallerRequest".
 */
export interface LookupCallerRequest {
  phone_e164: string;
}
/**
 * This interface was referenced by `ToolContract`'s JSON-Schema
 * via the `definition` "LookupCallerResponse".
 */
export interface LookupCallerResponse {
  /**
   * Exactly one record has this number.
   */
  matched: boolean;
  /**
   * Compare with the verification tool's subject_ref; only a match releases the context.
   */
  subject_ref?: string;
  /**
   * The read tools' answers for that record, keyed by tool, as if called once verified.
   */
  context?: {
    find_patient_appointments?: FindPatientAppointmentsResponse;
    get_ticket_status?: GetTicketStatusResponse;
  };
}
