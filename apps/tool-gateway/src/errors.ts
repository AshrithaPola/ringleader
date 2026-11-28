import type { ErrorCode, Slot } from "./generated/tools.js";

export const STATUS: Record<ErrorCode, number> = {
  invalid_request: 400,
  unauthorized: 401,
  wrong_deployment: 403,
  verification_required: 403,
  verification_locked: 403,
  already_verified: 409,
  routed_to_human: 202,
  write_rejected: 409,
  approval_timeout: 408,
  tool_not_enabled: 404,
  not_found: 404,
  slot_unavailable: 409,
  idempotency_key_reused: 409,
  outside_business_hours: 422,
  slot_in_past: 422,
  internal: 500,
};

/** A refusal the caller can be told about. Messages never contain PHI. */
export class ToolFailure extends Error {
  constructor(
    readonly code: ErrorCode,
    message: string,
    readonly alternatives?: Slot[],
  ) {
    super(message);
  }

  get status(): number {
    return STATUS[this.code];
  }

  body() {
    return {
      error: this.code,
      message: this.message,
      ...(this.alternatives ? { alternatives: this.alternatives } : {}),
    };
  }
}
