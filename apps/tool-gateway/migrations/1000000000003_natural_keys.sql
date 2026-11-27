-- Up Migration
-- Natural-key idempotency (D23): a retried change with a new idempotency key is recognised by
-- what it did, in which call. Which call booked or cancelled an appointment, and which
-- appointment a reschedule replaced.
alter table appointments
    add column booked_call_id    uuid,
    add column cancelled_call_id uuid,
    add column rescheduled_from  uuid references appointments (id) on delete set null;
create index appointments_rescheduled_from_idx on appointments (rescheduled_from)
    where rescheduled_from is not null;

-- Down Migration
drop index appointments_rescheduled_from_idx;
alter table appointments
    drop column rescheduled_from,
    drop column cancelled_call_id,
    drop column booked_call_id;
