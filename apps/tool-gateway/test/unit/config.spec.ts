import { mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { ConfigError, loadConfig, loadDeployment, repoRoot, tokenSetting } from "../../src/config.js";

const CLINIC = join(repoRoot(), "deployments/clinic-demo/deployment.yaml");
const TOKEN = "t".repeat(32);

describe("config", () => {
  it("loads the clinic deployment and its enabled tools", () => {
    const c = loadConfig({ DATABASE_URL: "postgresql://x", TOOL_GATEWAY_TOKEN: TOKEN });
    const [clinic] = c.deployments;
    expect(clinic!.customerId).toBe("clinic-demo");
    expect([...clinic!.enabledTools]).toContain("book_appointment");
    expect(clinic!.token).toBe(TOKEN);
    expect(c.host).toBe("127.0.0.1");
  });

  it("names every missing setting", () => {
    expect(() => loadConfig({})).toThrow("missing settings: DATABASE_URL");
    expect(() => loadConfig({ DATABASE_URL: "x" })).toThrow("missing settings: TOOL_GATEWAY_TOKEN");
  });

  it("refuses a short token", () => {
    expect(() => loadConfig({ DATABASE_URL: "x", TOOL_GATEWAY_TOKEN: "short" })).toThrow(
      /at least 32/,
    );
  });

  it("refuses a deployment that enables a tool the gateway doesn't have", () => {
    const dir = mkdtempSync(join(tmpdir(), "gw-"));
    const path = join(dir, "deployment.yaml");
    writeFileSync(
      path,
      readFileSync(CLINIC, "utf8").replace("- escalate_to_human", "- delete_everything"),
    );
    expect(() => loadDeployment(path)).toThrow(ConfigError);
    expect(() => loadDeployment(path)).toThrow(/delete_everything/);
  });

  it("refuses a deployment that fails the shared JSON Schema", () => {
    const dir = mkdtempSync(join(tmpdir(), "gw-"));
    const path = join(dir, "deployment.yaml");
    writeFileSync(path, readFileSync(CLINIC, "utf8").replace("schema_version: 1", "schema_version: 2"));
    expect(() => loadDeployment(path)).toThrow(/invalid deployment config/);
  });
});

describe("several deployments in one gateway (D26)", () => {
  const BOTH = "deployments/clinic-demo/deployment.yaml,deployments/it-helpdesk-demo/deployment.yaml";

  it("gives each deployment its own token setting", () => {
    expect(tokenSetting("it-helpdesk-demo")).toBe("TOOL_GATEWAY_TOKEN_IT_HELPDESK_DEMO");
    const c = loadConfig({
      DATABASE_URL: "x",
      DEPLOYMENTS: BOTH,
      TOOL_GATEWAY_TOKEN_CLINIC_DEMO: "c".repeat(32),
      TOOL_GATEWAY_TOKEN_IT_HELPDESK_DEMO: "h".repeat(32),
    });
    expect(c.deployments.map((d) => [d.customerId, d.token[0]])).toEqual([
      ["clinic-demo", "c"],
      ["it-helpdesk-demo", "h"],
    ]);
  });

  it("names every missing token", () => {
    expect(() => loadConfig({ DATABASE_URL: "x", DEPLOYMENTS: BOTH })).toThrow(
      "missing settings: TOOL_GATEWAY_TOKEN_CLINIC_DEMO, TOOL_GATEWAY_TOKEN_IT_HELPDESK_DEMO",
    );
  });

  it("refuses one token for two deployments", () => {
    expect(() =>
      loadConfig({
        DATABASE_URL: "x",
        DEPLOYMENTS: BOTH,
        TOOL_GATEWAY_TOKEN_CLINIC_DEMO: "s".repeat(32),
        TOOL_GATEWAY_TOKEN_IT_HELPDESK_DEMO: "s".repeat(32),
      }),
    ).toThrow(/its own token/);
  });
});

describe("operator tokens (D50)", () => {
  const base = { DATABASE_URL: "x", TOOL_GATEWAY_TOKEN: TOKEN, ADMIN_TOKEN: "a".repeat(32) };
  const load = (OPERATOR_TOKENS: string) => loadConfig({ ...base, OPERATOR_TOKENS });

  it("reads name=token pairs; none means decisions are off", () => {
    expect(loadConfig(base).operators).toEqual([]);
    expect(load(`Dana Ruiz=${"d".repeat(32)}, Sam=${"s".repeat(40)}`).operators).toEqual([
      { name: "Dana Ruiz", token: "d".repeat(32) },
      { name: "Sam", token: "s".repeat(40) },
    ]);
  });

  it.each([
    [`=${"d".repeat(32)}`, /name=token/],
    ["Dana", /name=token/],
    [`Da<na>=${"d".repeat(32)}`, /name=token/],
    ["Dana=short", /at least 32/],
    [`Dana=${TOKEN}`, /differ from every other token/],
    [`Dana=${"a".repeat(32)}`, /differ from every other token/],
    [`Dana=${"d".repeat(32)},Sam=${"d".repeat(32)}`, /differ from every other token/],
    [`Dana=${"d".repeat(32)},Dana=${"e".repeat(32)}`, /listed twice/],
  ])("refuses %s", (raw, error) => {
    expect(() => load(raw)).toThrow(error);
  });
});
