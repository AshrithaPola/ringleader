/**
 * search_knowledge (D40) against real pgvector: scoped by the token's customer, current doc
 * versions only, same embedding model only, and the query never reaches the audit log.
 */
import { randomUUID } from "node:crypto";
import { join } from "node:path";
import request from "supertest";
import { afterAll, beforeAll, expect, it } from "vitest";
import { deploymentContext, loadDeployment, repoRoot } from "../../src/config.js";
import type { Deployment } from "../../src/generated/deployment.js";
import { type Fixture, setup } from "./fixture.js";

const OTHER_TOKEN = "knowledge-other-tenant-token-0123456789abcdef";
const MODEL = "test-model";
const DIM = 384;

/** A unit vector along one axis: chunk i is the exact match for query i. */
const axis = (i: number) => Array.from({ length: DIM }, (_, j) => (j === i ? 1 : 0));
const vec = (v: number[]) => `[${v.join(",")}]`;

let f: Fixture;
let other: Deployment;

async function addDoc(customer: string, docId: string, version: number, active: boolean, chunks: [string, number, string][]) {
  await f.db.query(
    `insert into knowledge_docs (customer_id, doc_id, version, title, effective, content_sha256, source_path, active)
     values ($1, $2, $3, 'T', '2026-11-28', $4, 'x.md', $5)`,
    [customer, docId, version, "a".repeat(64), active],
  );
  for (const [i, [slug, dim, text]] of chunks.entries()) {
    await f.db.query(
      `insert into knowledge_chunks (chunk_id, customer_id, doc_id, doc_version, section, ordinal, text, embedding_model, embedding)
       values ($1, $2, $3, $4, $5, $6, $7, $8, $9::vector)`,
      [`${customer}/${docId}@v${version}#${slug}`, customer, docId, version, slug, i, text, MODEL, vec(axis(dim))],
    );
  }
}

beforeAll(async () => {
  const clinic = loadDeployment(join(repoRoot(), "deployments/clinic-demo/deployment.yaml"));
  other = { ...clinic, customer: { ...clinic.customer, id: `gw-other-${randomUUID().slice(0, 8)}` } };
  f = await setup((d) => d, [deploymentContext(other, OTHER_TOKEN)]);
  await addDoc(f.customerId, "policies", 1, false, [["old-fee", 0, "Old: a 30 dollar fee."]]);
  await addDoc(f.customerId, "policies", 2, true, [["fee", 0, "A 40 dollar fee."], ["parking", 1, "Free parking."]]);
  await addDoc(other.customer.id, "policies", 1, true, [["secret", 2, "The other tenant's policy."]]);
});
afterAll(async () => {
  const c = await f.db.connect();
  try {
    await c.query("begin");
    await c.query("set local ringleader.audit_purge = 'on'");
    for (const table of ["knowledge_docs", "tool_audit_log", "call_sessions"]) {
      await c.query(`delete from ${table} where customer_id = $1`, [other.customer.id]);
    }
    await c.query("commit");
  } finally {
    c.release();
  }
  await f.close();
});

const search = (vector: number[], opts: { token?: string; model?: string; callId?: string } = {}) =>
  f.call(
    "search_knowledge",
    { query: "is there a fee, my name is Jordan", query_embedding: vector, embedding_model: opts.model ?? MODEL },
    { token: opts.token, callId: opts.callId },
  );

it("returns this customer's nearest chunks, best first, from the active version only", async () => {
  const res = await search(axis(0));
  expect(res.status).toBe(200);
  const ids = res.body.chunks.map((c: { chunk_id: string }) => c.chunk_id);
  expect(ids[0]).toBe(`${f.customerId}/policies@v2#fee`);
  expect(res.body.chunks[0].score).toBe(1);
  expect(ids).not.toContain(`${f.customerId}/policies@v1#old-fee`); // superseded version
});

it("never returns another customer's chunk, even for its exact embedding", async () => {
  const mine = await search(axis(2));
  expect(mine.body.chunks.every((c: { chunk_id: string }) => c.chunk_id.startsWith(`${f.customerId}/`))).toBe(true);
  const theirs = await search(axis(0), { token: OTHER_TOKEN });
  expect(theirs.status).toBe(200);
  expect(theirs.body.chunks.map((c: { chunk_id: string }) => c.chunk_id)).toEqual([
    `${other.customer.id}/policies@v1#secret`,
  ]);
});

it("only compares vectors from the same embedding model", async () => {
  const res = await search(axis(0), { model: "another-model" });
  expect(res.status).toBe(200);
  expect(res.body.chunks).toEqual([]);
});

it("keeps the query and its embedding out of the audit log", async () => {
  const callId = randomUUID();
  await search(axis(0), { callId });
  const { rows } = await f.db.query("select request from tool_audit_log where call_id = $1", [callId]);
  expect(rows).toEqual([
    { request: { query: "[TEXT]", query_embedding: "[EMBEDDING]", embedding_model: MODEL, top_k: 3 } },
  ]);
});

it("refuses an embedding of the wrong size", async () => {
  const res = await search(axis(0).slice(0, 10));
  expect(res.status).toBe(400);
  expect(res.body.error).toBe("invalid_request");
});

it("needs no verified caller", async () => {
  const res = await request(f.app.getHttpServer())
    .post("/tools/search_knowledge")
    .set("Authorization", `Bearer ${OTHER_TOKEN}`)
    .set("X-Call-Id", randomUUID())
    .send({ query: "fee", query_embedding: axis(2), embedding_model: MODEL });
  expect(res.status).toBe(200);
});
