/**
 * lookup_caller (D41): at call start the runtime looks up the calling number, read-only, while
 * the greeting plays. Caller ID can be spoofed, so this never verifies anyone and never touches
 * call_sessions' verified fields. It returns the read tools' answers for the one matching record
 * (as if called once verified) and an opaque subject_ref. The runtime keeps them from the LLM
 * and releases them only when verification returns the same subject_ref.
 */
import { CATALOG, type ToolName } from "../contract.js";
import type * as T from "../generated/tools.js";
import { HANDLERS, type ToolContext } from "./handlers.js";
import { subjectRef } from "./subject.js";

const TABLES = { patient: "patients", employee: "employees" } as const;

export const PREFETCH_HANDLERS = {
  async lookup_caller(ctx: ToolContext, req: T.LookupCallerRequest): Promise<T.LookupCallerResponse> {
    const enabled = new Set(ctx.deployment.tools.enabled);
    // Whom this deployment verifies: the subject kind of its enabled verification tools.
    const kinds = [
      ...new Set(
        (Object.keys(CATALOG) as ToolName[])
          .filter((t) => enabled.has(t) && CATALOG[t].verifies)
          .map((t) => CATALOG[t].verifies!),
      ),
    ];
    if (kinds.length !== 1) return { matched: false };
    const kind = kinds[0]!;
    const { rows } = await ctx.db.query<{ id: string }>(
      `select id from ${TABLES[kind]} where customer_id = $1 and phone_e164 = $2 limit 2`,
      [ctx.customerId, req.phone_e164],
    );
    if (rows.length !== 1) return { matched: false }; // none, or a shared number: never guess
    const id = rows[0]!.id;
    // The audit row names the record that was read, as for any read (D23).
    if (kind === "patient") ctx.audit.patientId = id;
    else ctx.audit.employeeId = id;
    const asVerified: ToolContext = {
      ...ctx,
      patientId: kind === "patient" ? id : null,
      employeeId: kind === "employee" ? id : null,
      audit: {},
    };
    const context: Record<string, unknown> = {};
    for (const tool of CATALOG.lookup_caller.prefetches ?? []) {
      const entry = CATALOG[tool];
      if (!enabled.has(tool) || entry.subject !== kind || entry.changes_records) continue;
      context[tool] = await HANDLERS[tool](asVerified, {} as never);
    }
    return { matched: true, subject_ref: subjectRef(ctx.callId, id), context };
  },
};
