-- Up Migration
-- Per-turn metadata: ids and categories only, never text. The output guardrail records the
-- replies it rewrote (D39); knowledge retrieval records the chunk ids an answer cites (D40).
alter table transcript_turns add column metadata jsonb not null default '{}'::jsonb
  check (jsonb_typeof(metadata) = 'object');

-- Down Migration
alter table transcript_turns drop column metadata;
