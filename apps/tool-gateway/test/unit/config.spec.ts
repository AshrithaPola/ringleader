import { mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { ConfigError, loadConfig, loadDeployment, repoRoot } from "../../src/config.js";

const CLINIC = join(repoRoot(), "deployments/clinic-demo/deployment.yaml");
const TOKEN = "t".repeat(32);

describe("config", () => {
  it("loads the clinic deployment and its enabled tools", () => {
    const c = loadConfig({ DATABASE_URL: "postgresql://x", TOOL_GATEWAY_TOKEN: TOKEN });
    expect(c.deployment.customer.id).toBe("clinic-demo");
    expect([...c.enabledTools]).toContain("book_appointment");
    expect(c.host).toBe("127.0.0.1");
  });

  it("names every missing setting", () => {
    expect(() => loadConfig({})).toThrow("missing settings: DATABASE_URL, TOOL_GATEWAY_TOKEN");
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
