-- Up Migration
-- Staged rollout (D46): writes that a person does (shadow) or approves (assisted) instead of
-- the agent. `request` is the tool request as the agent made it, kept so an approved write
-- can be carried out; like the appointments and tickets it would create, it may hold PHI
-- (a visit reason). `summary` is what the dashboard shows: the request with PHI fields as
-- placeholders, plus non-identifying details such as the slot's time.
create table pending_writes (
    id               uuid primary key default uuidv7(),
    customer_id      text not null,
    call_id          uuid not null references call_sessions (call_id) on delete cascade,
    tool             text not null,
    mode             text not null check (mode in ('shadow', 'assisted')),
    status           text not null check (status in ('routed', 'done', 'pending', 'approved', 'rejected', 'expired')),
    request          jsonb not null,
    summary          jsonb not null default '{}'::jsonb,
    idempotency_key  text not null,
    decided_by       text,
    decided_at       timestamptz,
    reason           text check (length(reason) <= 300),
    -- assisted: what carrying out an approved write came to ('ok' or a refusal such as
    -- slot_unavailable, when the slot went while the caller held).
    outcome          text,
    created_at       timestamptz not null default now(),
    unique (customer_id, call_id, idempotency_key)
);
create index pending_writes_open_idx on pending_writes (customer_id, status, created_at);

-- Down Migration
drop table pending_writes;
