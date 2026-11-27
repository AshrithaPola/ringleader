-- Up Migration
-- Ticketing tools (D26): employees who call a helpdesk, their tickets and password reset
-- requests. Like the clinic tables, every row carries customer_id.

create table employees (
    id              uuid primary key default uuidv7(),
    customer_id     text not null,
    employee_number text not null,           -- as on the badge, e.g. E10234
    first_name      text not null,
    last_name       text not null,
    phone_e164      text not null check (phone_e164 ~ '^\+[1-9][0-9]{6,14}$'),
    email           text,
    department      text,
    created_at      timestamptz not null default now(),
    unique (customer_id, employee_number)
);

create sequence ticket_number_seq start 4000;

create table tickets (
    id              uuid primary key default uuidv7(),
    customer_id     text not null,
    ticket_number   text not null default ('INC-' || lpad(nextval('ticket_number_seq')::text, 6, '0')),
    employee_id     uuid not null references employees (id) on delete cascade,
    category        text not null check (category in
                      ('vpn', 'password', 'wifi', 'email', 'hardware', 'software', 'access', 'other')),
    priority        text not null default 'normal' check (priority in ('low', 'normal', 'high')),
    status          text not null default 'open' check (status in
                      ('open', 'in_progress', 'waiting_on_user', 'resolved', 'closed')),
    summary         text not null,           -- PHI-like free text: the caller's own words
    created_via     text not null default 'phone_agent'
                      check (created_via in ('phone_agent', 'portal', 'email', 'technician')),
    created_call_id uuid,                    -- natural-key idempotency (D23, D26)
    created_at      timestamptz not null default now(),
    updated_at      timestamptz not null default now(),
    unique (customer_id, ticket_number)
);
create index tickets_employee_idx on tickets (employee_id, created_at desc);

create table password_reset_requests (
    id              uuid primary key default uuidv7(),
    customer_id     text not null,
    employee_id     uuid not null references employees (id) on delete cascade,
    system          text not null check (system in ('sso', 'email', 'vpn', 'laptop')),
    status          text not null default 'pending' check (status in ('pending', 'sent', 'expired')),
    created_call_id uuid,
    created_at      timestamptz not null default now()
);
create index password_resets_employee_idx on password_reset_requests (employee_id, created_at desc);

-- A call verifies as a patient (scheduling tools) or an employee (ticketing tools).
alter table call_sessions
    add column verified_employee_id uuid references employees (id) on delete set null;
alter table tool_audit_log add column employee_id uuid;

-- Down Migration
alter table tool_audit_log drop column employee_id;
alter table call_sessions drop column verified_employee_id;
drop table password_reset_requests;
drop table tickets;
drop sequence ticket_number_seq;
drop table employees;
