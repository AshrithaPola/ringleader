/** The tool contract (packages/tool-schema/tools.schema.json), loaded once: catalog + validators. */
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { Ajv2020, type ValidateFunction } from "ajv/dist/2020.js";
import addFormatsModule from "ajv-formats";

const addFormats = addFormatsModule as unknown as (ajv: Ajv2020) => Ajv2020;

export const TOOL_NAMES = [
  "verify_caller",
  "find_patient_appointments",
  "search_open_slots",
  "book_appointment",
  "reschedule_appointment",
  "cancel_appointment",
  "escalate_to_human",
  "verify_employee",
  "create_ticket",
  "get_ticket_status",
  "request_password_reset",
  "search_knowledge",
  "lookup_caller",
] as const;
export type ToolName = (typeof TOOL_NAMES)[number];

/** Who a tool works on, once verified: a clinic's patient or a company's employee. */
export type SubjectKind = "patient" | "employee";

interface CatalogEntry {
  request: string;
  response: string;
  requires_verified_caller: boolean;
  changes_records: boolean;
  subject: SubjectKind | null;
  verifies?: SubjectKind;
  /** Commitments Ava may state once this tool succeeded in the call (output guardrail, D39). */
  backs_claims?: string[];
  /** The runtime embeds `from` into `into` with a local model before calling (D40). */
  embeds?: { from: string; into: string; model_field: string };
  /** Called by the runtime itself, never offered to the LLM (D41). */
  runtime_only?: boolean;
  /** Read tools whose answers lookup_caller preloads for the matched record (D41). */
  prefetches?: ToolName[];
}

export interface JsonSchema {
  type?: string;
  properties?: Record<string, JsonSchema>;
  required?: string[];
  $ref?: string;
  "x-phi"?: string;
  [key: string]: unknown;
}

function findSchema(): string {
  let dir = dirname(fileURLToPath(import.meta.url));
  for (;;) {
    const candidate = join(dir, "packages", "tool-schema", "tools.schema.json");
    try {
      return readFileSync(candidate, "utf8");
    } catch {
      const parent = dirname(dir);
      if (parent === dir) throw new Error("tools.schema.json not found");
      dir = parent;
    }
  }
}

const SCHEMA = JSON.parse(findSchema()) as {
  $id: string;
  $defs: Record<string, JsonSchema>;
  "x-tools": Record<ToolName, CatalogEntry>;
};

const catalogNames = Object.keys(SCHEMA["x-tools"]).sort();
if (catalogNames.join() !== [...TOOL_NAMES].sort().join()) {
  throw new Error(`tool catalog drift: schema has ${catalogNames.join(", ")}`);
}

export const CATALOG: Readonly<Record<ToolName, CatalogEntry>> = SCHEMA["x-tools"];

const ajv = addFormats(new Ajv2020({ allErrors: true, strict: true, useDefaults: true }));
ajv.addKeyword({ keyword: "x-phi", schemaType: "string" });
ajv.addKeyword({ keyword: "x-tools", schemaType: "object" });
ajv.addSchema(SCHEMA);

const validators = new Map<string, ValidateFunction>();

/** Validator for a $defs entry. With useDefaults, it also fills defaults (e.g. limit) in place. */
export function validatorFor(def: string): ValidateFunction {
  let v = validators.get(def);
  if (!v) {
    v = ajv.getSchema(`${SCHEMA.$id}#/$defs/${def}`);
    if (!v) throw new Error(`no $defs/${def} in tools.schema.json`);
    validators.set(def, v);
  }
  return v;
}

export function definition(def: string): JsonSchema {
  const d = SCHEMA.$defs[def];
  if (!d) throw new Error(`no $defs/${def}`);
  return d;
}

/** Validate one value against a property's own subschema (used to decide what the audit keeps). */
export function validProperty(def: string, prop: string, value: unknown): boolean {
  const key = `${def}.${prop}`;
  let v = validators.get(key);
  if (!v) {
    v = ajv.compile({ $ref: `${SCHEMA.$id}#/$defs/${def}/properties/${prop}` });
    validators.set(key, v);
  }
  return v(value) as boolean;
}
