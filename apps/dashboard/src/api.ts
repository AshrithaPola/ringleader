/** The gateway's read-only admin API, through the dev proxy (vite.config.ts). */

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
  flow: { kind: "yaml"; start: string; nodes: string[] } | { kind: "built-in scheduling graph" };
}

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

export class ApiError extends Error {}

async function get<T>(path: string): Promise<T> {
  const res = await fetch(`/api/admin${path}`);
  if (!res.ok) {
    const body = (await res.json().catch(() => ({}))) as { message?: string };
    throw new ApiError(body.message ?? `HTTP ${res.status}`);
  }
  return (await res.json()) as T;
}

export const api = {
  deployments: () => get<DeploymentSummary[]>("/deployments"),
  calls: (customer?: string) =>
    get<CallSummary[]>(`/calls${customer ? `?customer=${encodeURIComponent(customer)}` : ""}`),
  call: (id: string) => get<CallDetail>(`/calls/${encodeURIComponent(id)}`),
};

/** A link to the call's trace in Grafana's Explore (Tempo datasource, D27). */
export function traceUrl(traceId: string, grafana = import.meta.env.VITE_GRAFANA_URL ?? "http://localhost:3000"): string {
  const panes = { a: { datasource: "tempo", queries: [{ refId: "A", datasource: { type: "tempo", uid: "tempo" }, queryType: "traceql", query: traceId }] } };
  return `${grafana}/explore?schemaVersion=1&panes=${encodeURIComponent(JSON.stringify(panes))}`;
}
