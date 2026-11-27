import { cleanup, render, screen, within } from "@testing-library/react";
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

function serve(routes: Record<string, unknown>, status = 200) {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      const path = url.replace("/api/admin", "").split("?")[0]!;
      const body = routes[path];
      return new Response(JSON.stringify(body ?? { message: "nope" }), { status: body ? status : 404 });
    }),
  );
}

beforeEach(() => {
  serve({ "/deployments": DEPLOYMENTS, "/calls": CALLS, [`/calls/${CALL_ID}`]: DETAIL });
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
