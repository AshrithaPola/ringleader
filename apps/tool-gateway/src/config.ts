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

/** One customer deployment served by this gateway, and the token its voice runtime uses. */
export interface DeploymentContext {
  token: string;
  deployment: Deployment;
  customerId: string;
  enabledTools: ReadonlySet<ToolName>;
}

export interface GatewayConfig {
  port: number;
  host: string;
  databaseUrl: string;
  deployments: DeploymentContext[];
  /** The dashboard's read-only API (D30); off when unset. */
  adminToken?: string;
  /**
   * Who may decide staged-rollout writes (D46, D50): one token per person, from
   * OPERATOR_TOKENS="name=token,name=token". The name is stored as decided_by. Decisions are
   * off when there are none; the admin token alone can't decide.
   */
  operators?: Operator[];
}

export interface Operator {
  name: string;
  token: string;
}

export function parseOperators(raw: string | undefined, taken: string[]): Operator[] {
  const operators: Operator[] = [];
  for (const item of (raw ?? "").split(",").map((s) => s.trim()).filter(Boolean)) {
    const at = item.lastIndexOf("=");
    const name = at > 0 ? item.slice(0, at).trim() : "";
    const token = at > 0 ? item.slice(at + 1).trim() : "";
    if (!name || name.length > 80 || !/^[\p{L}\p{N} .'_-]+$/u.test(name)) {
      throw new ConfigError("OPERATOR_TOKENS: each entry is name=token, the name up to 80 letters");
    }
    if (token.length < MIN_TOKEN_LENGTH) {
      throw new ConfigError(`OPERATOR_TOKENS: ${name}'s token must be at least ${MIN_TOKEN_LENGTH} characters`);
    }
    if (taken.includes(token) || operators.some((o) => o.token === token)) {
      throw new ConfigError(`OPERATOR_TOKENS: ${name}'s token must differ from every other token`);
    }
    if (operators.some((o) => o.name === name)) {
      throw new ConfigError(`OPERATOR_TOKENS: ${name} is listed twice`);
    }
    operators.push({ name, token });
  }
  return operators;
}

export function deploymentContext(deployment: Deployment, token: string): DeploymentContext {
  return {
    token,
    deployment,
    customerId: deployment.customer.id,
    enabledTools: new Set(deployment.tools.enabled as ToolName[]),
  };
}

/** TOOL_GATEWAY_TOKEN_<CUSTOMER_ID>, e.g. TOOL_GATEWAY_TOKEN_IT_HELPDESK_DEMO. */
export const tokenSetting = (customerId: string) =>
  `TOOL_GATEWAY_TOKEN_${customerId.toUpperCase().replace(/-/g, "_")}`;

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

/**
 * DEPLOYMENTS=a.yaml,b.yaml serves several customers, each with its own token
 * (TOOL_GATEWAY_TOKEN_<CUSTOMER_ID>). Without it: DEPLOYMENT (default the clinic demo) with
 * TOOL_GATEWAY_TOKEN, as before (D26).
 */
export function loadConfig(env: NodeJS.ProcessEnv): GatewayConfig {
  if (!env.DATABASE_URL?.trim()) throw new ConfigError("missing settings: DATABASE_URL");
  const multi = Boolean(env.DEPLOYMENTS?.trim());
  const paths = multi
    ? env.DEPLOYMENTS!.split(",").map((p) => p.trim()).filter(Boolean)
    : [env.DEPLOYMENT?.trim() || "deployments/clinic-demo/deployment.yaml"];
  if (!multi && !env.TOOL_GATEWAY_TOKEN?.trim()) {
    throw new ConfigError("missing settings: TOOL_GATEWAY_TOKEN");
  }
  const deployments = paths.map((p) => loadDeployment(resolve(repoRoot(), p)));
  const missing: string[] = [];
  const contexts = deployments.map((d) => {
    const name = multi ? tokenSetting(d.customer.id) : "TOOL_GATEWAY_TOKEN";
    const token = env[name]?.trim() ?? "";
    if (!token) missing.push(name);
    return { name, ctx: deploymentContext(d, token) };
  });
  if (missing.length) throw new ConfigError(`missing settings: ${missing.join(", ")}`);
  for (const { name, ctx } of contexts) {
    if (ctx.token.length < MIN_TOKEN_LENGTH) {
      throw new ConfigError(
        `${name} must be at least ${MIN_TOKEN_LENGTH} characters (openssl rand -hex 32)`,
      );
    }
  }
  const ids = contexts.map((c) => c.ctx.customerId);
  if (new Set(ids).size !== ids.length) throw new ConfigError("two deployments share a customer id");
  const tokens = contexts.map((c) => c.ctx.token);
  if (new Set(tokens).size !== tokens.length) {
    throw new ConfigError("each deployment needs its own token, so one can't act as another");
  }
  const adminToken = env.ADMIN_TOKEN?.trim() || undefined;
  if (adminToken !== undefined) {
    if (adminToken.length < MIN_TOKEN_LENGTH) {
      throw new ConfigError(`ADMIN_TOKEN must be at least ${MIN_TOKEN_LENGTH} characters`);
    }
    if (tokens.includes(adminToken)) {
      throw new ConfigError("ADMIN_TOKEN must differ from every deployment's token");
    }
  }
  return {
    port: Number(env.PORT ?? 8100),
    host: env.HOST ?? "127.0.0.1",
    databaseUrl: env.DATABASE_URL.trim(),
    deployments: contexts.map((c) => c.ctx),
    adminToken,
    operators: parseOperators(env.OPERATOR_TOKENS, [...tokens, ...(adminToken ? [adminToken] : [])]),
  };
}
