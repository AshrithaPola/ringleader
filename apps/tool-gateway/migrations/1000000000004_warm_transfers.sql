-- Up Migration
-- Warm transfers in flight (voice runtime, D24/D25). Written by the voice runtime, like
-- transcripts; every change is a conditional update, so two processes, or one that restarted
-- mid-transfer, can never both connect or both fall back.
create table warm_transfers (
    room           text primary key,  -- conference name, rl-<caller CallSid>
    call_id        uuid not null references call_sessions (call_id) on delete cascade,
    customer_id    text not null,
    caller_sid     text not null,
    staff_sid      text,               -- the front desk call, once Twilio created it
    staff_answered boolean not null default false,
    accepted       boolean not null default false,  -- staff pressed 1
    settled        boolean not null default false,  -- connected, or handed to the cold transfer
    caller_gone    boolean not null default false,  -- caller hung up while on hold
    created_at     timestamptz not null default now(),
    updated_at     timestamptz not null default now()
);
create index warm_transfers_call_idx on warm_transfers (call_id);

-- Down Migration
drop table warm_transfers;
