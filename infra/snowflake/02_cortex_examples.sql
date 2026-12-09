-- Ring Leader on Snowflake (D36): Cortex AI function examples over redacted calls.
-- NOT YET VERIFIED against a real account. Syntax checked against docs.snowflake.com on
-- 2026-11-27: AI_CLASSIFY, AI_SENTIMENT, AI_AGG and AI_SUMMARIZE_AGG are generally available;
-- regional availability varies (AI_SENTIMENT is not in AWS eu-west-1 or ap-southeast-2 without
-- cross-region inference). Every function bills Cortex credits per token: try them on a
-- LIMIT first. Run as RINGLEADER_ANALYST.
-- On a trial account every AI_* function below is refused ("not available for trial
-- accounts", 2026-12-09); Cortex Analyst (03_semantic_view.sql) does work on a trial.
--
-- Only redacted text is here, so Cortex never sees PII; [NAME]-style placeholders stay as is.

use role RINGLEADER_ANALYST;
use warehouse RINGLEADER_WH;
use database RINGLEADER;

-- One document per call: the caller's side of the conversation, in order.
create or replace temporary view CALLER_TEXT as
select CALL_ID, CUSTOMER_ID,
       listagg(TEXT, ' ') within group (order by SEQ) as CALLER_TEXT
  from RAW.TRANSCRIPT_TURNS
 where ROLE = 'caller'
 group by CALL_ID, CUSTOMER_ID;

-- 1. Classify each call's intent with Cortex, independently of the crew, and see where the two
--    disagree. AI_CLASSIFY returns {"labels": [...]}; single-label mode is the default.
select c.CALL_ID, c.CUSTOMER_ID, s.INTENT as crew_intent,
       AI_CLASSIFY(
           c.CALLER_TEXT,
           ['book an appointment', 'reschedule an appointment', 'cancel an appointment',
            'open a support ticket', 'check a ticket', 'reset a password',
            'talk to a person', 'general question'],
           {'task_description': 'What did the caller phone about?'}
       ):labels[0]::varchar as cortex_intent
  from CALLER_TEXT c
  left join CURATED.CALL_SUMMARIES s using (CALL_ID)
 limit 50;

-- 2. Sentiment per call, overall and on the aspects callers care about, next to the crew's.
--    AI_SENTIMENT returns {"categories": [{"name": "overall", "sentiment": ...}, ...]}.
select c.CALL_ID, s.SENTIMENT as crew_sentiment,
       AI_SENTIMENT(c.CALLER_TEXT, ['wait time', 'helpfulness', 'outcome']) as cortex_sentiment
  from CALLER_TEXT c
  left join CURATED.CALL_SUMMARIES s using (CALL_ID)
 limit 50;

-- 3. Crew and Cortex sentiment agreement rate per customer (a cheap check on the crew).
with scored as (
    select c.CUSTOMER_ID, s.SENTIMENT as crew,
           AI_SENTIMENT(c.CALLER_TEXT):categories[0]:sentiment::varchar as cortex
      from CALLER_TEXT c join CURATED.CALL_SUMMARIES s using (CALL_ID)
)
select CUSTOMER_ID, count(*) as calls, avg(iff(crew = cortex, 1, 0)) as agreement
  from scored group by CUSTOMER_ID;

-- 4. Why does a checklist item fail? One paragraph per customer and item, from the evidence.
select CUSTOMER_ID, CHECK_ID, count(*) as failures,
       AI_AGG(EVIDENCE, 'These are QA auditor notes on calls that failed one checklist item. '
                        || 'In three sentences, say what usually went wrong and what to change.')
           as pattern
  from CURATED.QA_CHECKS
 where RESULT = 'fail'
 group by CUSTOMER_ID, CHECK_ID
 order by failures desc;

-- 5. A weekly digest per customer from the crew's summaries.
select CUSTOMER_ID, date_trunc('week', ANALYZED_AT) as week,
       AI_SUMMARIZE_AGG(SUMMARY) as digest
  from CURATED.CALL_SUMMARIES
 group by CUSTOMER_ID, week
 order by week desc;
