-- Up Migration
-- What the opening told the caller (D45): the AI disclosure and recording consent as spoken,
-- and whether the opening was delivered. Deployment text and timestamps only, never caller data.
alter table calls add column compliance jsonb not null default '{}'::jsonb
  check (jsonb_typeof(compliance) = 'object');

-- Down Migration
alter table calls drop column compliance;
