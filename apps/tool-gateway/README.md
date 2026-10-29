# tool-gateway (Phase 2)

TypeScript service that exposes typed, audited tools to the voice runtime:
`find_available_slots`, `lookup_appointments`, `book_appointment`, `reschedule_appointment`,
`cancel_appointment`, `escalate_to_human`.

Planned shape:

- Tool input/output types generated from JSON Schema (same approach as `packages/deployment-schema`).
- Per-deployment auth: the runtime calls with a service token scoped to one `customer_id`.
- Verification gate: tools listed in `verification.required_for_tools` refuse to run until the
  call session is marked verified.
- Append-only audit log of every tool call (who, what, when, result), with PHI fields redacted.
- Backed by the Postgres schema in `infra/db/schema.sql`.

Not built yet.
