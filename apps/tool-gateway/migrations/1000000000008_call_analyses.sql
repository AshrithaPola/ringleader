-- Up Migration
-- The post-call crew's result per call (D34, D37): summary, QA score and the follow-up draft,
-- written by the Temporal workflow's write_results step. Built only from redacted text. The
-- follow-up draft is stored for staff to review and is never sent. One row per call: a re-run
-- workflow replaces it (upsert), so retries never duplicate.
create table call_analyses (
    call_id      uuid primary key references calls (id) on delete cascade,
    customer_id  text not null,
    crew_version text not null,
    result       jsonb not null,           -- postcall_models.CrewResult
    qa_score     double precision,         -- passed / applicable; null when nothing applied
    cost_usd     double precision not null,
    usage_source text not null check (usage_source in ('provider', 'estimate')),
    created_at   timestamptz not null default now(),
    updated_at   timestamptz not null default now()
);
create index call_analyses_customer_idx on call_analyses (customer_id, created_at desc);

-- Down Migration
drop table call_analyses;
