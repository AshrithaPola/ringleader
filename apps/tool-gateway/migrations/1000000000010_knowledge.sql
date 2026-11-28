-- Up Migration
-- Knowledge retrieval (D40): versioned knowledge docs per deployment, chunked by structure and
-- embedded by a small local model, searched with pgvector. Written by
-- `python -m voice_runtime.knowledge index`; read by the gateway's search_knowledge tool, which
-- scopes every search by the token's customer.
create extension if not exists vector;

create table knowledge_docs (
  customer_id text not null,
  doc_id text not null check (doc_id ~ '^[a-z0-9][a-z0-9-]{0,62}$'),
  version integer not null check (version >= 1),
  title text not null,
  effective date not null,
  content_sha256 text not null check (content_sha256 ~ '^[0-9a-f]{64}$'),
  source_path text not null,
  active boolean not null default true,
  indexed_at timestamptz not null default now(),
  primary key (customer_id, doc_id, version)
);
-- One current version per doc; older versions stay for audit (what a past call could cite).
create unique index knowledge_docs_one_active on knowledge_docs (customer_id, doc_id) where active;

create table knowledge_chunks (
  chunk_id text primary key,
  customer_id text not null,
  doc_id text not null,
  doc_version integer not null,
  section text not null,
  ordinal integer not null check (ordinal >= 0),
  text text not null,
  embedding_model text not null,
  embedding vector(384) not null,
  foreign key (customer_id, doc_id, doc_version)
    references knowledge_docs (customer_id, doc_id, version) on delete cascade,
  unique (customer_id, doc_id, doc_version, ordinal)
);
create index knowledge_chunks_customer on knowledge_chunks (customer_id, embedding_model);
create index knowledge_chunks_embedding on knowledge_chunks using hnsw (embedding vector_cosine_ops);

-- Down Migration
drop table knowledge_chunks;
drop table knowledge_docs;
drop extension if exists vector;
