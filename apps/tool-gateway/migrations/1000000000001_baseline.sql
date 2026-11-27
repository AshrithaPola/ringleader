-- Up Migration
-- Baseline: the schema as it was when it lived in infra/db/schema.sql (Phase 0-1).
-- `if not exists` everywhere, so databases created from that file adopt it unchanged.
-- PHI lives only in `patients` (and appointment.reason). See docs/ARCHITECTURE.md#phi-data-flow.
-- Every row carries customer_id: one database serves many deployments, scoped by tenant.

create extension if not exists btree_gist;  -- lets the slot exclusion constraint mix = and &&

create table if not exists providers (
    id                   uuid primary key default uuidv7(),
    customer_id          text not null,
    full_name            text not null,
    specialty            text not null,
    accepts_new_patients boolean not null default true,
    created_at           timestamptz not null default now()
);
create index if not exists providers_customer_idx on providers (customer_id);

create table if not exists patients (
    id            uuid primary key default uuidv7(),
    customer_id   text not null,
    mrn           text not null,
    first_name    text not null,
    last_name     text not null,
    date_of_birth date not null,
    phone_e164    text not null check (phone_e164 ~ '^\+[1-9][0-9]{6,14}$'),
    email         text,
    created_at    timestamptz not null default now(),
    unique (customer_id, mrn)
);
-- Caller verification looks patients up by name + DOB.
create index if not exists patients_verify_idx
    on patients (customer_id, lower(last_name), date_of_birth);
create index if not exists patients_phone_idx on patients (customer_id, phone_e164);

create table if not exists appointment_slots (
    id          uuid primary key default uuidv7(),
    customer_id text not null,
    provider_id uuid not null references providers (id) on delete cascade,
    starts_at   timestamptz not null,
    ends_at     timestamptz not null,
    visit_type  text not null check (visit_type in ('in_person', 'telehealth')),
    check (ends_at > starts_at),
    -- A provider can never have two overlapping slots.
    exclude using gist (provider_id with =, tstzrange(starts_at, ends_at) with &&)
);
create index if not exists slots_search_idx on appointment_slots (customer_id, starts_at);

create table if not exists appointments (
    id           uuid primary key default uuidv7(),
    customer_id  text not null,
    patient_id   uuid not null references patients (id) on delete cascade,
    slot_id      uuid not null references appointment_slots (id) on delete restrict,
    status       text not null default 'booked'
                 check (status in ('booked', 'cancelled', 'completed', 'no_show')),
    reason       text,  -- PHI: free-text visit reason
    booked_via   text not null default 'phone_agent'
                 check (booked_via in ('phone_agent', 'front_desk', 'portal')),
    created_at   timestamptz not null default now(),
    updated_at   timestamptz not null default now(),
    cancelled_at timestamptz
);
create index if not exists appointments_patient_idx on appointments (patient_id);
-- At most one live booking per slot; cancelled rows don't block rebooking.
create unique index if not exists appointments_one_booking_per_slot
    on appointments (slot_id) where status = 'booked';

-- Calls and their transcripts. Written once at call end by the voice runtime.
-- Transcript text is redacted before insert (voice_runtime.redaction); `redacted` says it ran.
create table if not exists calls (
    id          uuid primary key,  -- the runtime's call_id, so rows join to log lines
    customer_id text not null,
    channel     text not null check (channel in ('webrtc', 'phone')),
    started_at  timestamptz not null,
    ended_at    timestamptz not null,
    check (ended_at >= started_at)
);
create index if not exists calls_customer_started_idx on calls (customer_id, started_at desc);

create table if not exists transcript_turns (
    id          uuid primary key default uuidv7(),
    customer_id text not null,
    call_id     uuid not null references calls (id) on delete cascade,
    seq         integer not null check (seq >= 0),
    role        text not null check (role in ('caller', 'agent')),
    text        text not null,
    interrupted boolean not null default false,  -- agent turn cut off by the caller
    redacted    boolean not null,  -- true = redaction ran before insert; false = raw text
    spoken_at   timestamptz not null,
    unique (call_id, seq)  -- also the index for the call_id foreign key
);

-- Down Migration
drop table if exists transcript_turns;
drop table if exists calls;
drop table if exists appointments;
drop table if exists appointment_slots;
drop table if exists patients;
drop table if exists providers;
