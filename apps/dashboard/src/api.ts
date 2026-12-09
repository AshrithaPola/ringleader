/** The gateway's admin API, through the dev proxy (vite.config.ts). Read-only but for rollout decisions (D46). */

export interface DeploymentSummary {
  customer_id: string;
  name: string;
  vertical: string;
  persona: string;
  language: string;
  voice: string;
  tools: string[];
  verification: { required_fields: string[]; required_for_tools: string[]; max_attempts: number };
  business_hours: {
    timezone: string;
    weekly: Record<string, { open: string; close: string }[]>;
    holidays?: string[];
  };
  escalation: { handoff_number: string; keywords: string[] };
  pii_entities: string[];
  flow: { kind: "yaml"; start: string; nodes: string[] };
  rollout: { mode: "shadow" | "assisted" | "full"; approval_timeout_s: number };
}

/** A write held for an operator (assisted) or handed to a person (shadow), D46. */
export interface PendingWrite {
  id: string;
  customer_id: string;
  call_id: string;
  tool: string;
  mode: "shadow" | "assisted";
  status: "routed" | "done" | "pending" | "approved" | "rejected" | "expired";
  // The request with PHI as placeholders, and when/with whom from a dry run: never who.
  summary: { request?: Record<string, unknown>; preview?: Record<string, string | number> };
  decided_by: string | null;
  decided_at: string | null;
  reason: string | null;
  outcome: string | null;
  created_at: string;
}

export type Decision = "approve" | "reject" | "done";

export interface CallSummary {
  call_id: string;
  customer_id: string;
  channel: string;
  started_at: string;
  duration_s: number;
  turns: number;
  outcome: string;
  trace_id: string | null;
}

export interface Turn {
  seq: number;
  role: "caller" | "agent";
  text: string | null; // null: not redacted yet, so withheld
  redaction: "rules" | "rules+presidio" | "withheld";
  interrupted: boolean;
  spoken_at: string;
}

export interface CallDetail extends Omit<CallSummary, "turns"> {
  transcript: Turn[];
  tool_calls: {
    tool: string;
    outcome: string;
    status_code: number;
    replayed: boolean;
    created_at: string;
    request: Record<string, unknown>;
  }[];
  transfers: {
    room: string;
    staff_answered: boolean;
    accepted: boolean;
    settled: boolean;
    caller_gone: boolean;
    created_at: string;
  }[];
}

/** Post-call analysis of one call, from the local warehouse (D34, D36, D38). */
export interface CheckResult {
  check_id: string;
  check: string | null; // the item's text from deployment.yaml
  result: "pass" | "fail" | "n/a";
  evidence: string;
}

export interface CallAnalysis {
  summary: {
    intent: string;
    outcome: string;
    resolved: boolean;
    escalation_reason: string | null;
    sentiment: "positive" | "neutral" | "negative" | "mixed";
    summary: string;
    crew_version: string;
    llm_model: string;
    cost_usd: number;
    usage_source: "provider" | "estimate";
    /** The summary or follow-up claiming a change no successful tool made (D56, D64). */
    contradictions: string[];
  };
  qa: { score: number | null; checks_applicable: number; checks_failed: number; checks: CheckResult[] };
  /** What the output guardrail changed in this call's replies, by kind (D70). Categories only. */
  guardrail: Record<string, number>;
  followup: { channel: "sms" | "email"; subject: string | null; body: string; status: string } | null;
}

export interface QaItem {
  check_id: string;
  check: string | null;
  applicable: number;
  failed: number;
  not_applicable: number;
  fail_rate: number | null;
}

export interface QaCustomer {
  customer_id: string;
  name: string;
  calls: number;
  /** Audited calls whose summary or follow-up claims a change no successful tool made. */
  contradicted: number;
  /** Every call in the warehouse for this customer, analysed or not. */
  loaded_calls: number;
  /** Output guardrail events by kind (D70): how many, and in how many calls. */
  guardrail: Record<string, { events: number; calls: number }>;
  checks: QaItem[];
}

export class ApiError extends Error {}
export class NotFound extends ApiError {}

async function get<T>(path: string, base = "/api/admin"): Promise<T> {
  const res = await fetch(`${base}${path}`);
  if (res.status === 404 && base === "/api/warehouse") throw new NotFound("not analysed yet");
  if (!res.ok) {
    const body = (await res.json().catch(() => ({}))) as { message?: string };
    throw new ApiError(body.message ?? `HTTP ${res.status}`);
  }
  return (await res.json()) as T;
}

async function post<T>(path: string, body: unknown, headers: Record<string, string> = {}): Promise<T> {
  const res = await fetch(`/api/admin${path}`, {
    method: "POST",
    headers: { "Content-Type": "application/json", ...headers },
    body: JSON.stringify(body),
  });
  if (!res.ok) {
    const err = (await res.json().catch(() => ({}))) as { message?: string };
    throw new ApiError(err.message ?? `HTTP ${res.status}`);
  }
  return (await res.json()) as T;
}

export const api = {
  deployments: () => get<DeploymentSummary[]>("/deployments"),
  calls: (customer?: string) =>
    get<CallSummary[]>(`/calls${customer ? `?customer=${encodeURIComponent(customer)}` : ""}`),
  call: (id: string) => get<CallDetail>(`/calls/${encodeURIComponent(id)}`),
  analysis: (id: string) => get<CallAnalysis>(`/calls/${encodeURIComponent(id)}`, "/api/warehouse"),
  qa: () => get<QaCustomer[]>("/qa", "/api/warehouse"),
  approvals: (all = false) => get<PendingWrite[]>(`/approvals${all ? "?status=all" : ""}`),
  /** Needs the deciding person's own operator token (D50); the proxy's admin token can't decide. */
  decide: (id: string, decision: Decision, operatorToken: string, reason?: string) =>
    post<PendingWrite>(`/approvals/${encodeURIComponent(id)}/${decision}`, reason ? { reason } : {}, {
      "X-Operator-Token": operatorToken,
    }),
};

/** A link to the call's trace in Grafana's Explore (Tempo datasource, D27). */
export function traceUrl(traceId: string, grafana = import.meta.env.VITE_GRAFANA_URL ?? "http://localhost:3000"): string {
  const panes = { a: { datasource: "tempo", queries: [{ refId: "A", datasource: { type: "tempo", uid: "tempo" }, queryType: "traceql", query: traceId }] } };
  return `${grafana}/explore?schemaVersion=1&panes=${encodeURIComponent(JSON.stringify(panes))}`;
}

/** What each output guardrail kind means, for people reviewing calls (D39, D43, D63, D68). */
export const GUARDRAIL_KINDS: Record<string, string> = {
  action: "said a change (booked, cancelled) that no tool made",
  knowledge: "stated a policy, price or hours not in the approved knowledge",
  instructions: "repeated its own instructions",
  time: "offered a date or time that wasn't offered by a search",
  reasoning_leak: "spoke its own reasoning (taken out)",
  repeated_question: "asked the same question again in one reply (taken out)",
};
