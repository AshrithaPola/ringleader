/**
 * Knowledge retrieval (D40): the nearest chunks of this deployment's current knowledge docs.
 *
 * - Scoped by the token's customer, never by the request: one customer's call can't read another
 *   customer's documents, however the embedding is made.
 * - Only the active version of each doc is searched, and only chunks embedded by the same model
 *   as the query (vectors from different models aren't comparable).
 * - Read-only and public information: no verified caller needed. The query text and its
 *   embedding are x-phi, so the audit row keeps placeholders.
 */
import type * as T from "../generated/tools.js";
import type { ToolContext } from "./handlers.js";

const DEFAULT_TOP_K = 3;

interface ChunkRow {
  chunk_id: string;
  doc_id: string;
  doc_version: number;
  section: string;
  text: string;
  score: number;
}

export const KNOWLEDGE_HANDLERS = {
  async search_knowledge(
    ctx: ToolContext,
    req: T.SearchKnowledgeRequest,
  ): Promise<T.SearchKnowledgeResponse> {
    const { rows } = await ctx.db.query<ChunkRow>(
      `select c.chunk_id, c.doc_id, c.doc_version, c.section, c.text,
              1 - (c.embedding <=> $2::vector) as score
         from knowledge_chunks c
         join knowledge_docs d
           on d.customer_id = c.customer_id and d.doc_id = c.doc_id and d.version = c.doc_version
        where c.customer_id = $1 and d.active and c.embedding_model = $3
        order by c.embedding <=> $2::vector
        limit $4`,
      [ctx.customerId, `[${req.query_embedding.join(",")}]`, req.embedding_model, req.top_k ?? DEFAULT_TOP_K],
    );
    return {
      chunks: rows.map((r) => ({ ...r, score: Math.round(Number(r.score) * 1000) / 1000 })),
    };
  },
};
