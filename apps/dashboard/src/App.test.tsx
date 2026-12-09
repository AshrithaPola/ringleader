import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { traceUrl } from "./api";
import { App, route } from "./App";
import { formatDuration } from "./pages/Calls";

const DEPLOYMENTS = [
  {
    customer_id: "clinic-demo",
    name: "Maple Grove Family Clinic",
    vertical: "healthcare",
    persona: "Ava",
    language: "en-US",
    voice: "aura-2-thalia-en",
    tools: ["verify_caller", "book_appointment"],
    verification: { required_fields: ["full_name", "date_of_birth"], required_for_tools: ["book_appointment"], max_attempts: 2 },
    business_hours: { timezone: "America/New_York", weekly: { mon: [{ open: "08:00", close: "17:00" }], sun: [] }, holidays: ["2026-12-25"] },
    escalation: { handoff_number: "+12025550143", keywords: ["chest pain"] },
    pii_entities: ["person_name"],
    flow: { kind: "yaml", start: "greet", nodes: ["greet", "verify", "request", "offer_slots"] },
    rollout: { mode: "assisted", approval_timeout_s: 45 },
  },
  {
    customer_id: "it-helpdesk-demo",
    name: "Brightline Freight IT Service Desk",
    vertical: "it_helpdesk",
    persona: "Max",
    language: "en-US",
    voice: "aura-2-orion-en",
    tools: ["verify_employee", "create_ticket"],
    verification: { required_fields: ["employee_id", "phone_last4"], required_for_tools: ["create_ticket"], max_attempts: 3 },
    business_hours: { timezone: "America/Chicago", weekly: { mon: [{ open: "07:00", close: "19:00" }] } },
    escalation: { handoff_number: "+13125550142", keywords: ["ransomware"] },
    pii_entities: ["employee_id"],
    flow: { kind: "yaml", start: "greet", nodes: ["greet", "verify", "triage"] },
    rollout: { mode: "shadow", approval_timeout_s: 45 },
  },
];
const CALL_ID = "0b0e7a5e-7f4e-4b3e-9a51-3c6b8a2f7d10";
const CALLS = [
  { call_id: CALL_ID, customer_id: "clinic-demo", channel: "phone", started_at: "2030-03-04T15:00:00Z", duration_s: 95, turns: 4, outcome: "booked", trace_id: "a".repeat(32) },
];
const DETAIL = {
  ...CALLS[0],
  transcript: [
    { seq: 0, role: "agent", text: "Thanks for calling, this is Ava.", redaction: "rules", interrupted: false, spoken_at: "" },
    { seq: 1, role: "caller", text: "My name is [NAME].", redaction: "rules+presidio", interrupted: false, spoken_at: "" },
    { seq: 2, role: "caller", text: null, redaction: "withheld", interrupted: false, spoken_at: "" },
  ],
  tool_calls: [{ tool: "book_appointment", outcome: "ok", status_code: 200, replayed: true, created_at: "", request: { slot_id: "s1" } }],
  transfers: [],
};

const ANALYSIS = {
  summary: {
    intent: "book a checkup", outcome: "booked Tuesday 2:30 PM", resolved: true, escalation_reason: null,
    sentiment: "positive", summary: "The caller booked a checkup for Tuesday.", crew_version: "crew-1",
    llm_model: "anthropic/claude-haiku-5-5", cost_usd: 0.000585, usage_source: "provider",
    contradictions: [],
  },
  qa: {
    score: 0.5, checks_applicable: 2, checks_failed: 1,
    checks: [
      { check_id: "verified_before_changes", check: "Ava confirmed name and DOB first.", result: "pass", evidence: "[3] DOB given before [5] booking" },
      { check_id: "read_back", check: "Ava read the slot back.", result: "fail", evidence: "[6] booked without reading back" },
      { check_id: "emergency_handled", check: "Emergencies sent to 911.", result: "n/a", evidence: "no emergency" },
    ],
  },
  guardrail: {},
  followup: { channel: "sms", subject: null, body: "You're booked for Tuesday at 2:30 PM, [NAME].", status: "draft" },
};
const QA = [
  {
    customer_id: "clinic-demo", name: "Maple Grove Family Clinic", calls: 4, contradicted: 1, loaded_calls: 5,
    guardrail: { action: { events: 1, calls: 1 }, reasoning_leak: { events: 3, calls: 2 } },
    checks: [
      { check_id: "verified_before_changes", check: "x", applicable: 4, failed: 0, not_applicable: 0, fail_rate: 0 },
      { check_id: "read_back", check: "x", applicable: 4, failed: 3, not_applicable: 0, fail_rate: 0.75 },
      { check_id: "emergency_handled", check: "x", applicable: 0, failed: 0, not_applicable: 4, fail_rate: null },
    ],
  },
  { customer_id: "it-helpdesk-demo", name: "Brightline Freight IT Service Desk", calls: 0, contradicted: 0, loaded_calls: 0, guardrail: {}, checks: [] },
];

function serve(routes: Record<string, unknown>, status = 200) {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      const path = url.replace(/^\/api\/(admin|warehouse)/, (_m, api: string) => (api === "warehouse" ? "/warehouse" : "")).split("?")[0]!;
      const body = routes[path];
      return new Response(JSON.stringify(body ?? { message: "nope" }), { status: body ? status : 404 });
    }),
  );
}

beforeEach(() => {
  serve({
    "/deployments": DEPLOYMENTS, "/calls": CALLS, [`/calls/${CALL_ID}`]: DETAIL,
    [`/warehouse/calls/${CALL_ID}`]: ANALYSIS, "/warehouse/qa": QA,
  });
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  window.location.hash = "";
});

describe("routes", () => {
  it("parses the hash", () => {
    expect(route("")).toEqual({ page: "calls", customer: undefined });
    expect(route("#/calls?customer=it-helpdesk-demo")).toEqual({ page: "calls", customer: "it-helpdesk-demo" });
    expect(route(`#/calls/${CALL_ID}`)).toEqual({ page: "call", id: CALL_ID });
    expect(route("#/config/clinic-demo")).toEqual({ page: "config", id: "clinic-demo" });
  });
});

describe("calls list", () => {
  it("shows calls with customer name, duration and outcome", async () => {
    render(<App />);
    const row = (await screen.findByText("booked")).closest("tr")!;
    expect(within(row).getByText("Maple Grove Family Clinic")).toBeTruthy();
    expect(within(row).getByText("1m 35s")).toBeTruthy();
    expect(within(row).getByRole("link").getAttribute("href")).toBe(`#/calls/${CALL_ID}`);
  });

  it("filters by customer through the API", async () => {
    window.location.hash = "#/calls?customer=it-helpdesk-demo";
    render(<App />);
    await screen.findByText("booked");
    const urls = vi.mocked(fetch).mock.calls.map((c) => String(c[0]));
    expect(urls).toContain("/api/admin/calls?customer=it-helpdesk-demo");
  });
});

describe("call detail", () => {
  it("shows the redacted transcript, withholds unredacted turns, links the trace", async () => {
    window.location.hash = `#/calls/${CALL_ID}`;
    render(<App />);
    expect(await screen.findByText("My name is [NAME].")).toBeTruthy();
    expect(screen.getByText("rule pass + Presidio")).toBeTruthy();
    expect(screen.getAllByText("not redacted yet: withheld").length).toBeGreaterThan(0);
    const trace = screen.getByRole("link", { name: "Open in Grafana" });
    expect(trace.getAttribute("href")).toContain("explore");
    expect(trace.getAttribute("href")).toContain("a".repeat(32));
    expect(screen.getByText(/ok \(replayed\)/)).toBeTruthy();
  });

  it("says when the API refuses", async () => {
    window.location.hash = "#/calls/0b0e7a5e-0000-4b3e-9a51-3c6b8a2f7d10";
    render(<App />);
    expect((await screen.findByRole("alert")).textContent).toContain("Couldn't load this call");
  });
});

describe("config viewer", () => {
  it("shows each customer's setup, including a YAML graph", async () => {
    window.location.hash = "#/config/it-helpdesk-demo";
    render(<App />);
    expect(await screen.findByText("from deployment.yaml: greet → verify → triage")).toBeTruthy();
    expect(screen.getByText("employee_id + phone_last4 (max 3 attempts)")).toBeTruthy();
    expect(screen.getByText("ransomware")).toBeTruthy();
  });

  it("defaults to the first customer and shows closed days", async () => {
    window.location.hash = "#/config";
    render(<App />);
    expect(await screen.findByText("from deployment.yaml: greet → verify → request → offer_slots")).toBeTruthy();
    expect(screen.getAllByText("closed").length).toBeGreaterThan(0);
  });
});

describe("helpers", () => {
  it("formats durations and builds trace links", () => {
    expect(formatDuration(9)).toBe("9s");
    expect(formatDuration(125)).toBe("2m 05s");
    expect(traceUrl("b".repeat(32), "http://grafana.test")).toMatch(/^http:\/\/grafana\.test\/explore\?/);
  });

  it("explains a gateway that isn't reachable", async () => {
    serve({}, 401);
    render(<App />);
    expect((await screen.findByRole("alert")).textContent).toContain("admin API");
  });
});

describe("post-call analysis (D38)", () => {
  it("shows the summary, the QA score, each checklist result and the draft on a call", async () => {
    window.location.hash = `#/calls/${CALL_ID}`;
    render(<App />);
    expect(await screen.findByText("The caller booked a checkup for Tuesday.")).toBeTruthy();
    expect(screen.getByLabelText("QA score").textContent).toBe("50%");
    const checks = within(screen.getByRole("table", { name: "QA checklist" }));
    expect(checks.getByText("read_back").closest("tr")?.textContent).toContain("✗ fail");
    expect(checks.getByText("read_back").getAttribute("title")).toBe("Ava read the slot back.");
    expect(checks.getByText("emergency_handled").closest("tr")?.textContent).toContain("n/a");
    expect(screen.getByText("sms · draft, never sent")).toBeTruthy();
    expect(screen.getByText("You're booked for Tuesday at 2:30 PM, [NAME].")).toBeTruthy();
    expect(screen.getByText(/\$0\.0006/)).toBeTruthy();
  });

  it("flags a summary that claims a change no tool made (D64)", async () => {
    const flag = "summary.outcome says booked, but no tool that backs it succeeded";
    serve({
      "/deployments": DEPLOYMENTS, [`/calls/${CALL_ID}`]: DETAIL,
      [`/warehouse/calls/${CALL_ID}`]: { ...ANALYSIS, summary: { ...ANALYSIS.summary, contradictions: [flag] } },
    });
    window.location.hash = `#/calls/${CALL_ID}`;
    render(<App />);
    const flags = within(await screen.findByRole("alert", { name: "Contradiction flags" }));
    expect(flags.getByText(flag)).toBeTruthy();
    expect(screen.getByText("Contradictions").nextElementSibling?.textContent).toBe("1");
  });

  it("shows no flags for a summary the tool log backs", async () => {
    window.location.hash = `#/calls/${CALL_ID}`;
    render(<App />);
    expect(await screen.findByText("The caller booked a checkup for Tuesday.")).toBeTruthy();
    expect(screen.queryByRole("alert", { name: "Contradiction flags" })).toBeNull();
    expect(screen.getByText("Contradictions").nextElementSibling?.textContent).toBe("none");
  });

  it("counts the guardrail's events on a call by kind (D70)", async () => {
    serve({
      "/deployments": DEPLOYMENTS, [`/calls/${CALL_ID}`]: DETAIL,
      [`/warehouse/calls/${CALL_ID}`]: { ...ANALYSIS, guardrail: { repeated_question: 1, reasoning_leak: 2 } },
    });
    window.location.hash = `#/calls/${CALL_ID}`;
    render(<App />);
    const table = within(await screen.findByRole("table", { name: "Guardrail events" }));
    const rows = table.getAllByRole("row").slice(1).map((r) => r.textContent ?? "");
    expect(rows).toHaveLength(2);
    expect(rows[0]).toContain("reasoning_leak2"); // most first
    expect(rows[0]).toContain("spoke its own reasoning");
    expect(rows[1]).toContain("repeated_question1");
  });

  it("says when the guardrail changed nothing on a call", async () => {
    window.location.hash = `#/calls/${CALL_ID}`;
    render(<App />);
    expect((await screen.findByLabelText("Guardrail events")).textContent).toBe(
      "Nothing in Ava's replies was rewritten or taken out.",
    );
  });

  it("counts guardrail events per customer on the QA overview (D70)", async () => {
    window.location.hash = "#/qa";
    render(<App />);
    const table = within(await screen.findByRole("table", { name: "Guardrail events for clinic-demo" }));
    const rows = table.getAllByRole("row").slice(1).map((r) => r.textContent ?? "");
    expect(rows[0]).toBe("reasoning_leak32 / 540%");
    expect(rows[1]).toBe("action11 / 520%");
    // A customer with no calls loaded shows nothing for the guardrail.
    expect(screen.queryByLabelText("Guardrail events for it-helpdesk-demo")).toBeNull();
  });

  it("says when a customer's calls had no guardrail events", async () => {
    serve({ "/deployments": DEPLOYMENTS, "/warehouse/qa": [{ ...QA[0], guardrail: {} }] });
    window.location.hash = "#/qa";
    render(<App />);
    expect((await screen.findByLabelText("Guardrail events for clinic-demo")).textContent).toBe(
      "No guardrail events in 5 calls.",
    );
  });

  it("says when a call hasn't been analysed yet", async () => {
    serve({ "/deployments": DEPLOYMENTS, [`/calls/${CALL_ID}`]: DETAIL });
    window.location.hash = `#/calls/${CALL_ID}`;
    render(<App />);
    expect(await screen.findByText(/Not analysed yet/)).toBeTruthy();
    expect(screen.getByText("My name is [NAME].")).toBeTruthy(); // the rest of the page still loads
  });

  it("lists fail rate by checklist item per customer, worst first", async () => {
    window.location.hash = "#/qa";
    render(<App />);
    const table = within(await screen.findByRole("table", { name: "QA fail rates for clinic-demo" }));
    const rows = table.getAllByRole("row").slice(1).map((r) => r.textContent ?? "");
    expect(rows[0]).toContain("read_back");
    expect(rows[0]).toContain("75%");
    expect(rows[0]).toContain("3 / 4");
    expect(rows[2]).toContain("emergency_handled");
    expect(rows[2]).toContain("n/a");
    expect(screen.getByText("No audited calls yet.")).toBeTruthy();
    expect(screen.getByRole("link", { name: "QA" }).getAttribute("aria-current")).toBe("page");
    expect(screen.getByLabelText("Contradicted calls for clinic-demo").textContent).toBe(
      "1 call with a summary or follow-up claiming a change that no tool made.",
    );
    expect(screen.queryByLabelText("Contradicted calls for it-helpdesk-demo")).toBeNull(); // no audited calls
  });

  it("routes #/qa", () => {
    expect(route("#/qa")).toEqual({ page: "qa" });
  });
});

const PENDING = {
  id: "0190f0a0-0000-7000-8000-000000000001", customer_id: "clinic-demo", call_id: CALL_ID,
  tool: "book_appointment", mode: "assisted", status: "pending",
  summary: { request: { slot_id: "s1", reason: "[TEXT]" }, preview: { starts_at: "2030-03-05T10:00:00-05:00", provider_name: "Dr. Adaeze Okafor", visit_type: "in_person" } },
  decided_by: null, decided_at: null, reason: null, outcome: null, created_at: "2030-03-04T15:00:00Z",
};
const ROUTED = {
  ...PENDING, id: "0190f0a0-0000-7000-8000-000000000002", customer_id: "it-helpdesk-demo",
  tool: "create_ticket", mode: "shadow", status: "routed", summary: { preview: { category: "vpn", priority: "high" } },
};

/** GETs as serve() does; POSTs recorded and answered with the decided row. */
function serveApprovals(rows: unknown[]) {
  const posts: { url: string; body: unknown; operator?: string }[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === "POST") {
        const headers = init.headers as Record<string, string>;
        posts.push({ url, body: JSON.parse(String(init.body)), operator: headers["X-Operator-Token"] });
        return new Response(JSON.stringify({ ...PENDING, status: "approved" }), { status: 200 });
      }
      const path = url.replace(/^\/api\/admin/, "").split("?")[0]!;
      const body = path === "/deployments" ? DEPLOYMENTS : path === "/approvals" ? rows : undefined;
      return new Response(JSON.stringify(body ?? { message: "nope" }), { status: body ? 200 : 404 });
    }),
  );
  return posts;
}

describe("approval queue (D46)", () => {
  it("routes #/approvals", () => {
    expect(route("#/approvals")).toEqual({ page: "approvals" });
  });

  it("lists held and routed writes with PHI-free details and each customer's mode", async () => {
    serveApprovals([PENDING, ROUTED]);
    window.location.hash = "#/approvals";
    render(<App />);
    const table = within(await screen.findByRole("table", { name: "Approval queue" }));
    const held = table.getByText("Book appointment").closest("tr")!;
    expect(held.textContent).toContain("Dr. Adaeze Okafor");
    expect(held.textContent).toContain("caller holding");
    expect(held.textContent).not.toContain("[TEXT]");
    const routed = table.getByText("Create ticket").closest("tr")!;
    expect(routed.textContent).toContain("vpn · high");
    expect(within(routed).getByRole("button", { name: "Mark done" })).toBeTruthy();
    expect(within(routed).queryByRole("button", { name: "Approve" })).toBeNull();
    expect(screen.getByText(/Maple Grove Family Clinic: assisted/)).toBeTruthy();
  });

  it("approves, and rejects with a reason, with the operator's own token (D50)", async () => {
    sessionStorage.clear();
    const posts = serveApprovals([PENDING]);
    window.location.hash = "#/approvals";
    render(<App />);
    const approve = (await screen.findByRole("button", { name: "Approve" })) as HTMLButtonElement;
    expect(approve.disabled).toBe(true); // no operator token yet
    fireEvent.change(screen.getByLabelText("Operator token"), { target: { value: "dana-token" } });
    expect(sessionStorage.getItem("ringleader.operatorToken")).toBe("dana-token");
    fireEvent.click(approve);
    await vi.waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0]).toEqual({
      url: `/api/admin/approvals/${PENDING.id}/approve`,
      body: {},
      operator: "dana-token",
    });

    fireEvent.change(screen.getByLabelText("Reason"), { target: { value: "slot held for a surgery" } });
    fireEvent.click(screen.getByRole("button", { name: "Reject" }));
    await vi.waitFor(() => expect(posts).toHaveLength(2));
    expect(posts[1]).toEqual({
      url: `/api/admin/approvals/${PENDING.id}/reject`,
      body: { reason: "slot held for a surgery" },
      operator: "dana-token",
    });
    sessionStorage.clear();
  });

  it("counts callers on hold in the tab's title", async () => {
    serveApprovals([PENDING, ROUTED]);
    document.title = "Ring Leader";
    window.location.hash = "#/approvals";
    render(<App />);
    await screen.findByRole("table", { name: "Approval queue" });
    await vi.waitFor(() => expect(document.title).toBe("(1 holding) Ring Leader"));
  });

  it("says when nothing is waiting", async () => {
    serveApprovals([]);
    window.location.hash = "#/approvals";
    render(<App />);
    expect(await screen.findByText("Nothing waiting.")).toBeTruthy();
  });

  it("shows the rollout mode in the configuration", async () => {
    window.location.hash = "#/config/clinic-demo";
    render(<App />);
    expect(await screen.findByText("assisted: writes wait up to 45s for approval")).toBeTruthy();
  });
});
