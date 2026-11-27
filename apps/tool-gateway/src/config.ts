import { existsSync, readFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { parse } from "yaml";
import { Ajv2020 } from "ajv/dist/2020.js";
import addFormatsModule from "ajv-formats";
import type { Deployment } from "./generated/deployment.js";
import { TOOL_NAMES, type ToolName } from "./contract.js";

const addFormats = addFormatsModule as unknown as (ajv: Ajv2020) => Ajv2020;
export const MIN_TOKEN_LENGTH = 32;

/** The repo root: the closest ancestor that holds packages/tool-schema (also true in Docker). */
export function repoRoot(from = dirname(fileURLToPath(import.meta.url))): string {
  let dir = from;
  while (!existsSync(join(dir, "packages", "tool-schema", "tools.schema.json"))) {
    const parent = dirname(dir);
    if (parent === dir) throw new Error("packages/tool-schema not found above " + from);
    dir = parent;
  }
  return dir;
}

export class ConfigError extends Error {}

export interface GatewayConfig {
  port: number;
  host: string;
  databaseUrl: string;
  token: string;
  deployment: Deployment;
  enabledTools: ReadonlySet<ToolName>;
}

/** Shape-check against the same JSON Schema the voice runtime uses, then the gateway's own rules. */
export function loadDeployment(path: string): Deployment {
  const root = repoRoot();
  const schema = JSON.parse(
    readFileSync(join(root, "packages", "deployment-schema", "deployment.schema.json"), "utf8"),
  );
  const ajv = addFormats(new Ajv2020({ allErrors: true, strict: false }));
  const validate = ajv.compile(schema);
  const raw: unknown = parse(readFileSync(path, "utf8"));
  if (!validate(raw)) {
    const problems = (validate.errors ?? []).map((e) => `${e.instancePath || "/"}: ${e.message}`);
    throw new ConfigError(`${path}: invalid deployment config\n  - ${problems.join("\n  - ")}`);
  }
  const deployment = raw as Deployment;
  // D4: tool names are free-form in the schema; the registry (this service) is the truth.
  const unknown = deployment.tools.enabled.filter((t) => !TOOL_NAMES.includes(t as ToolName));
  if (unknown.length) {
    throw new ConfigError(
      `${path}: tools.enabled lists tools this gateway doesn't have: ${unknown.join(", ")}`,
    );
  }
  return deployment;
}

export function loadConfig(env: NodeJS.ProcessEnv): GatewayConfig {
  const missing = ["DATABASE_URL", "TOOL_GATEWAY_TOKEN"].filter((k) => !env[k]?.trim());
  if (missing.length) throw new ConfigError(`missing settings: ${missing.join(", ")}`);
  const token = env.TOOL_GATEWAY_TOKEN!.trim();
  if (token.length < MIN_TOKEN_LENGTH) {
    throw new ConfigError(
      `TOOL_GATEWAY_TOKEN must be at least ${MIN_TOKEN_LENGTH} characters (openssl rand -hex 32)`,
    );
  }
  const path = resolve(
    repoRoot(),
    env.DEPLOYMENT?.trim() || "deployments/clinic-demo/deployment.yaml",
  );
  const deployment = loadDeployment(path);
  return {
    port: Number(env.PORT ?? 8100),
    host: env.HOST ?? "127.0.0.1",
    databaseUrl: env.DATABASE_URL!.trim(),
    token,
    deployment,
    enabledTools: new Set(deployment.tools.enabled as ToolName[]),
  };
}
