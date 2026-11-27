-- Up Migration
-- Tool gateway state: call sessions (caller verification), idempotency keys, audit log.

-- One row per call that has used a tool. The voice runtime's call_id is the key, so rows
-- join to calls, transcripts and log lines.
create table call_sessions (
    call_id               uuid primary key,
    customer_id           text not null,
    verified_patient_id   uuid references patients (id) on delete set null,
    verified_at           timestamptz,
    verification_attempts integer not null default 0 check (verification_attempts >= 0),
    created_at            timestamptz not null default now(),
    updated_at            timestamptz not null default now()
);
create index call_sessions_customer_idx on call_sessions (customer_id, created_at desc);

-- A retried booking with the same key gets the first response back instead of running again.
create table idempotency_keys (
    customer_id  text not null,
    key          text not null check (length(key) between 8 and 200),
    tool         text not null,
    call_id      uuid not null,
    request_hash text not null,   -- sha256 of the canonical request; a different body is refused
    status_code  integer not null,
    response     jsonb not null,
    created_at   timestamptz not null default now(),
    primary key (customer_id, key)
);

-- Every authenticated tool call. Values are redacted before insert: names, dates of birth and
-- free text never land here; record ids (slot, appointment) do.
create table tool_audit_log (
    id              uuid primary key default uuidv7(),
    customer_id     text not null,
    call_id         uuid,
    tool            text not null,
    request         jsonb not null,   -- redacted
    outcome         text not null,    -- "ok" or an error code
    status_code     integer not null,
    replayed        boolean not null default false,  -- answered from an idempotency key
    patient_id      uuid,             -- the verified caller, if any (an id, not a value)
    appointment_id  uuid,             -- the appointment created or changed, if any
    duration_ms     integer not null check (duration_ms >= 0),
    created_at      timestamptz not null default now()
);
create index tool_audit_log_call_idx on tool_audit_log (call_id, created_at);
create index tool_audit_log_customer_idx on tool_audit_log (customer_id, created_at desc);

-- Append-only: an audit log that can be edited isn't one. Rows are never updated; they can
-- only be deleted by a retention purge that says so explicitly in its own transaction:
--   begin; set local ringleader.audit_purge = 'on'; delete from tool_audit_log where ...; commit;
create function tool_audit_log_append_only() returns trigger language plpgsql as $$
begin
    if tg_op = 'DELETE' and current_setting('ringleader.audit_purge', true) = 'on' then
        return old;
    end if;
    raise exception 'tool_audit_log is append-only';
end;
$$;
create trigger tool_audit_log_no_update before update or delete on tool_audit_log
    for each row execute function tool_audit_log_append_only();

-- Down Migration
drop table tool_audit_log;
drop function tool_audit_log_append_only;
drop table idempotency_keys;
drop table call_sessions;
