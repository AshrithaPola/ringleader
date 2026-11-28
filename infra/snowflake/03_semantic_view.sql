-- Ring Leader on Snowflake (D36), step 3 of 3: the Cortex Analyst semantic view.
-- NOT YET VERIFIED against a real account. Run as RINGLEADER_ANALYST after 00 and 01.
-- The YAML below is semantic_model.yaml, verbatim (a test checks). Pass TRUE as a third
-- argument first to validate without creating anything.

use role RINGLEADER_ANALYST;
use warehouse RINGLEADER_WH;

call SYSTEM$CREATE_SEMANTIC_VIEW_FROM_YAML(
  'RINGLEADER.CURATED',
  $$
# Ring Leader post-call semantic view for Cortex Analyst (D36). NOT YET VERIFIED.
# Semantic-view YAML (docs.snowflake.com, views-semantic/semantic-view-yaml-spec, read
# 2026-11-27): Snowflake recommends semantic views over stage-hosted YAML for new work.
# 03_semantic_view.sql creates it with SYSTEM$CREATE_SEMANTIC_VIEW_FROM_YAML; a test keeps the
# copy embedded there identical to this file and checks every column against the tables.
name: ringleader_calls
description: >-
  Phone calls handled by Ring Leader voice agents, one deployment per customer, with the
  post-call crew's summary and QA audit of each. Text is redacted; placeholders like [NAME]
  replace personal details.
tables:
  - name: calls
    description: One row per finished call.
    base_table: {database: RINGLEADER, schema: RAW, table: CALLS}
    primary_key: {columns: [call_id]}
    dimensions:
      - name: call_id
        expr: CALL_ID
        data_type: VARCHAR
        description: The call's id; joins to everything else.
      - name: customer_id
        expr: CUSTOMER_ID
        data_type: VARCHAR
        synonyms: [customer, deployment, client]
        description: Which customer's phone line took the call.
        is_enum: true
        sample_values: [clinic-demo, it-helpdesk-demo]
      - name: channel
        expr: CHANNEL
        data_type: VARCHAR
        description: phone or webrtc (browser).
        is_enum: true
        sample_values: [phone, webrtc]
    time_dimensions:
      - name: started_at
        expr: STARTED_AT
        data_type: TIMESTAMP_TZ
        synonyms: [call time, date]
        description: When the call started.
    facts:
      - name: duration_s
        expr: DURATION_S
        data_type: NUMBER
        synonyms: [call length, duration]
        description: Call length in seconds.
    metrics:
      - name: call_count
        expr: COUNT(calls.call_id)
        synonyms: [number of calls, calls, volume]
        description: How many calls.
      - name: avg_duration_s
        expr: AVG(calls.duration_s)
        synonyms: [average call length]
        description: Average call length in seconds.

  - name: summaries
    description: The post-call crew's summary of each call, with its model cost.
    base_table: {database: RINGLEADER, schema: CURATED, table: CALL_SUMMARIES}
    primary_key: {columns: [call_id]}
    dimensions:
      - name: call_id
        expr: CALL_ID
        data_type: VARCHAR
      - name: intent
        expr: INTENT
        data_type: VARCHAR
        synonyms: [reason for calling, purpose]
        description: What the caller wanted, in a few words.
      - name: outcome
        expr: OUTCOME
        data_type: VARCHAR
        description: What actually happened.
      - name: resolved
        expr: RESOLVED
        data_type: BOOLEAN
        synonyms: [solved, successful]
        description: True if the caller got what they called for.
      - name: sentiment
        expr: SENTIMENT
        data_type: VARCHAR
        description: The caller's sentiment by the end of the call.
        is_enum: true
        sample_values: [positive, neutral, negative, mixed]
      - name: escalation_reason
        expr: ESCALATION_REASON
        data_type: VARCHAR
        synonyms: [transfer reason, why escalated]
        description: Why the call went to a person; null if it didn't.
    facts:
      - name: cost_usd
        expr: COST_USD
        data_type: FLOAT
        description: The crew's model cost for this call, in US dollars.
    metrics:
      - name: resolution_rate
        expr: AVG(IFF(summaries.resolved, 1, 0))
        synonyms: [resolved rate, success rate, containment]
        description: Share of calls resolved.
      - name: escalation_rate
        expr: AVG(IFF(summaries.escalation_reason IS NOT NULL, 1, 0))
        synonyms: [transfer rate]
        description: Share of calls handed to a person.
      - name: total_crew_cost_usd
        expr: SUM(summaries.cost_usd)
        description: Total post-call model spend.

  - name: qa_checks
    description: One row per QA checklist item per call; result is pass, fail or n/a.
    base_table: {database: RINGLEADER, schema: CURATED, table: QA_CHECKS}
    dimensions:
      - name: call_id
        expr: CALL_ID
        data_type: VARCHAR
      - name: check_id
        expr: CHECK_ID
        data_type: VARCHAR
        synonyms: [checklist item, QA check, rule]
        description: The checklist item, as named in the customer's deployment.yaml.
        is_enum: true
        sample_values: [verified_before_changes, read_back, correct_escalation, no_pii_leaked, emergency_handled]
      - name: result
        expr: RESULT
        data_type: VARCHAR
        is_enum: true
        sample_values: [pass, fail, n/a]
    metrics:
      - name: qa_fail_rate
        expr: COUNT_IF(qa_checks.result = 'fail') / NULLIF(COUNT_IF(qa_checks.result != 'n/a'), 0)
        synonyms: [failure rate, QA failures]
        description: Failed / applicable checks (n/a doesn't count).

relationships:
  - name: summaries_to_calls
    left_table: summaries
    right_table: calls
    relationship_columns:
      - {left_column: call_id, right_column: call_id}
  - name: qa_checks_to_calls
    left_table: qa_checks
    right_table: calls
    relationship_columns:
      - {left_column: call_id, right_column: call_id}

verified_queries:
  - name: fail_rate_by_check
    question: Which QA checklist items fail most often, per customer?
    sql: >-
      SELECT c.customer_id, q.check_id,
             COUNT_IF(q.result = 'fail') / NULLIF(COUNT_IF(q.result != 'n/a'), 0) AS fail_rate
      FROM __qa_checks AS q JOIN __calls AS c ON q.call_id = c.call_id
      GROUP BY c.customer_id, q.check_id ORDER BY fail_rate DESC NULLS LAST
    use_as_onboarding_question: true
  - name: resolution_by_week
    question: What was the resolution rate per customer each week?
    sql: >-
      SELECT c.customer_id, DATE_TRUNC('week', c.started_at) AS week,
             AVG(IFF(s.resolved, 1, 0)) AS resolution_rate
      FROM __summaries AS s JOIN __calls AS c ON s.call_id = c.call_id
      GROUP BY c.customer_id, week ORDER BY week DESC
    use_as_onboarding_question: true
  - name: escalation_reasons
    question: Why are calls being escalated to a person?
    sql: >-
      SELECT s.escalation_reason, COUNT(*) AS calls
      FROM __summaries AS s WHERE s.escalation_reason IS NOT NULL
      GROUP BY s.escalation_reason ORDER BY calls DESC
    use_as_onboarding_question: true
$$
);

-- Then ask in Snowsight (AI & ML > Cortex Analyst, pick RINGLEADER.CURATED.RINGLEADER_CALLS):
--   Which QA checklist items fail most often, per customer?
--   What was the resolution rate per customer each week?
--   Why are calls being escalated to a person?
