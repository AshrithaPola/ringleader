-- Ring Leader on Snowflake (D36), step 2 of 3: tables. NOT YET VERIFIED against a real account.
-- Mirrors apps/postcall/src/postcall/warehouse/tables.py exactly (a test compares the columns).
-- The loader replaces a call's rows in one transaction, so there are no keys to enforce here.

use role accountadmin;
use database RINGLEADER;

create table if not exists RAW.CALLS (
    CALL_ID     varchar,
    CUSTOMER_ID varchar,
    CHANNEL     varchar,
    STARTED_AT  timestamp_tz,
    ENDED_AT    timestamp_tz,
    DURATION_S  number(38,0),
    TRACE_ID    varchar,
    LOADED_AT   timestamp_tz
) comment = 'One row per finished call';

create table if not exists RAW.TRANSCRIPT_TURNS (
    CALL_ID     varchar,
    CUSTOMER_ID varchar,
    SEQ         number(38,0),
    ROLE        varchar,
    TEXT        varchar,
    SPOKEN_AT   timestamp_tz
) comment = 'Each turn after the rule pass and Presidio; never raw text';

create table if not exists RAW.TOOL_EVENTS (
    CALL_ID     varchar,
    CUSTOMER_ID varchar,
    SEQ         number(38,0),
    TOOL        varchar,
    OUTCOME     varchar,
    CALLED_AT   timestamp_tz
) comment = 'Tool calls in order, outcome only (requests stay in Postgres, redacted)';

create table if not exists RAW.GUARDRAIL_EVENTS (
    CALL_ID     varchar,
    CUSTOMER_ID varchar,
    SEQ         number(38,0),
    TURN_SEQ    number(38,0),
    KIND        varchar,
    REASON      varchar,
    SPOKEN_AT   timestamp_tz
) comment = 'Output guardrail events per agent turn: kind and reason only, never the words';

create table if not exists CURATED.CALL_SUMMARIES (
    CALL_ID           varchar,
    CUSTOMER_ID       varchar,
    CREW_VERSION      varchar,
    INTENT            varchar,
    OUTCOME           varchar,
    RESOLVED          boolean,
    ESCALATION_REASON varchar,
    SENTIMENT         varchar,
    SUMMARY           varchar,
    LLM_MODEL         varchar,
    INPUT_TOKENS      number(38,0),
    OUTPUT_TOKENS     number(38,0),
    COST_USD          float,
    USAGE_SOURCE      varchar,
    ANALYZED_AT       timestamp_tz,
    CONTRADICTIONS    varchar
) comment = 'The crew''s CallSummary, with tokens and cost per call';
-- Added later (D64): a JSON list of summary or follow-up claims no successful tool backs.
alter table CURATED.CALL_SUMMARIES add column if not exists CONTRADICTIONS varchar;

create table if not exists CURATED.QA_SCORES (
    CALL_ID           varchar,
    CUSTOMER_ID       varchar,
    CREW_VERSION      varchar,
    SCORE             float,
    CHECKS_APPLICABLE number(38,0),
    CHECKS_FAILED     number(38,0),
    ANALYZED_AT       timestamp_tz
) comment = 'QA score per call: passed / applicable checklist items';

create table if not exists CURATED.QA_CHECKS (
    CALL_ID     varchar,
    CUSTOMER_ID varchar,
    POSITION    number(38,0),
    CHECK_ID    varchar,
    RESULT      varchar,
    EVIDENCE    varchar
) comment = 'One row per checklist item per call: pass, fail or n/a';

create table if not exists CURATED.FOLLOWUP_DRAFTS (
    CALL_ID     varchar,
    CUSTOMER_ID varchar,
    CHANNEL     varchar,
    SUBJECT     varchar,
    BODY        varchar,
    STATUS      varchar
) comment = 'Draft follow-up messages for staff review. Never sent';
