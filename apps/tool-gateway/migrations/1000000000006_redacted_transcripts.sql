-- Up Migration
-- The post-call plane's output (D21, D28): transcript turns after the second, model-based
-- redaction pass. The future Snowflake export reads only this table, so a turn the pass hasn't
-- processed (or failed on) never reaches the warehouse.
create table redacted_transcripts (
    call_id     uuid not null references calls (id) on delete cascade,
    seq         integer not null,
    customer_id text not null,
    role        text not null check (role in ('caller', 'agent')),
    text        text not null,              -- after both passes
    found       jsonb not null default '{}', -- placeholder -> count added by this pass
    redactor    text not null,              -- e.g. presidio-2.2.366+en_core_web_sm-3.8.0
    spoken_at   timestamptz not null,
    created_at  timestamptz not null default now(),
    primary key (call_id, seq),
    foreign key (call_id, seq) references transcript_turns (call_id, seq) on delete cascade
);
create index redacted_transcripts_customer_idx on redacted_transcripts (customer_id, created_at desc);

-- Down Migration
drop table redacted_transcripts;
