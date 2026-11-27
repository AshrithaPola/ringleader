-- Up Migration
-- A call's OpenTelemetry trace id (D27), so the dashboard can link a call to its trace (D30).
alter table calls add column trace_id text check (trace_id ~ '^[0-9a-f]{32}$');

-- Down Migration
alter table calls drop column trace_id;
