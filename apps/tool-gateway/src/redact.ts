import { definition, validProperty } from "./contract.js";

/**
 * What the audit log stores instead of a request body.
 *
 * - x-phi fields (names, dates of birth, free text) become their placeholder: "[NAME]", "[DOB]".
 * - Other fields are kept only if they are valid for their schema (a uuid, an enum value, a
 *   date range). Anything else, which is where PHI would hide in a malformed request (a name
 *   typed into slot_id), becomes "[INVALID]".
 * - Unknown fields are dropped; only their count is kept, since a key can be PHI too.
 */
export function redactRequest(def: string, body: unknown): Record<string, unknown> {
  if (typeof body !== "object" || body === null || Array.isArray(body)) {
    return { _invalid_body: true };
  }
  const props = definition(def).properties ?? {};
  const out: Record<string, unknown> = {};
  let dropped = 0;
  for (const [key, value] of Object.entries(body)) {
    const prop = props[key];
    if (!prop) {
      dropped += 1;
    } else if (prop["x-phi"]) {
      out[key] = prop["x-phi"];
    } else {
      out[key] = validProperty(def, key, value) ? value : "[INVALID]";
    }
  }
  if (dropped) out._unknown_fields = dropped;
  return out;
}
