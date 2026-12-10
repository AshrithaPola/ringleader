-- Up Migration
-- What the call did, as the voice runtime saw it (D76): each tool's result and each transfer
-- to a person (started, failed or not started), for the post-call crew. A warm transfer leaves
-- no transcript line, and the gateway's tool log can be missing. Names, outcomes, reasons and
-- timestamps only, never caller data.
alter table calls add column events jsonb not null default '[]'::jsonb
  check (jsonb_typeof(events) = 'array');

-- Down Migration
alter table calls drop column events;
