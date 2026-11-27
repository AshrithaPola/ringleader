// Generate TypeScript types from the repo's JSON Schemas (the single source of truth).
// Run via `make codegen`; `make lint` fails if the output differs from what's committed.
import { readFile, writeFile } from "node:fs/promises";
import { compile } from "json-schema-to-typescript";

const root = new URL("../../../", import.meta.url);
const outputs = [
  ["packages/tool-schema/tools.schema.json", "apps/tool-gateway/src/generated/tools.ts"],
  ["packages/deployment-schema/deployment.schema.json", "apps/tool-gateway/src/generated/deployment.ts"],
];

for (const [input, output] of outputs) {
  const schema = JSON.parse(await readFile(new URL(input, root), "utf8"));
  const ts = await compile(schema, schema.title ?? "Root", {
    bannerComment: `/* Generated from ${input} by scripts/codegen.mjs. Do not edit. */`,
    additionalProperties: false,
    unreachableDefinitions: true,
    strictIndexSignatures: true,
    format: true,
  });
  await writeFile(new URL(output, root), ts);
}
