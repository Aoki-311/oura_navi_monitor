-- Read compatibility for facts written before BU identity was persisted.
CREATE OR REPLACE VIEW `${PROJECT_ID}.${DATASET_ID}.monitor_question_read_facts` AS
SELECT fact.* REPLACE (
  COALESCE(NULLIF(fact.space_id, 'unattributed'), proof.space_id, fact.space_id) AS space_id,
  COALESCE(NULLIF(fact.turn_id, ''), proof.turn_id) AS turn_id
)
FROM `${PROJECT_ID}.${DATASET_ID}.question_events` fact
LEFT JOIN `${PROJECT_ID}.${DATASET_ID}.monitor_legacy_event_identity` proof
  ON (fact.space_id IS NULL OR fact.space_id = 'unattributed'
      OR (fact.space_id = 'lcs' AND NULLIF(fact.turn_id, '') IS NULL))
  AND proof.event_family = 'question_received' AND fact.event_id = proof.event_id
  AND fact.user_id = proof.user_id AND fact.request_id = proof.request_id
  AND fact.conversation_id = proof.conversation_id
  AND (
    (fact.record_origin = 'canonical_event'
      AND fact.source_event_ts = proof.source_ts AND fact.question_ts = proof.event_ts
      AND (NULLIF(fact.turn_id, '') IS NULL OR fact.turn_id = proof.turn_id))
    -- Stored message and logged receipt clocks can differ, and the question
    -- envelope's message_id may identify the assistant. Require the request,
    -- turn and nonempty trace of the same employee and conversation instead.
    OR (fact.record_origin = 'firestore_history' AND proof.valid_business_question
      AND NULLIF(fact.turn_id, '') = proof.turn_id AND NULLIF(fact.trace_id, '') = proof.trace_id
      AND (fact.mode IS NULL OR fact.mode IN ('', 'unknown') OR fact.mode = proof.mode)
      AND DATE(fact.question_ts, '${MONITOR_TIMEZONE}') = DATE(proof.event_ts, '${MONITOR_TIMEZONE}'))
  );

CREATE OR REPLACE VIEW `${PROJECT_ID}.${DATASET_ID}.monitor_answer_read_facts` AS
SELECT fact.* REPLACE (
  COALESCE(NULLIF(fact.space_id, 'unattributed'), proof.space_id, fact.space_id) AS space_id,
  COALESCE(NULLIF(fact.turn_id, ''), proof.turn_id) AS turn_id
)
FROM `${PROJECT_ID}.${DATASET_ID}.answer_events` fact
LEFT JOIN `${PROJECT_ID}.${DATASET_ID}.monitor_legacy_event_identity` proof
  ON (fact.space_id IS NULL OR fact.space_id = 'unattributed'
      OR (fact.space_id = 'lcs' AND NULLIF(fact.turn_id, '') IS NULL))
  AND proof.event_family = 'answer_completed' AND fact.event_id = proof.event_id
  AND fact.user_id = proof.user_id AND fact.request_id = proof.request_id
  AND fact.conversation_id = proof.conversation_id
  AND (
    (fact.record_origin = 'canonical_event'
      AND fact.source_event_ts = proof.source_ts AND fact.answer_ts = proof.event_ts
      AND (NULLIF(fact.turn_id, '') IS NULL OR fact.turn_id = proof.turn_id))
    -- Stored message and logged receipt clocks can differ, and the question
    -- envelope's message_id may identify the assistant. Require the request,
    -- turn and nonempty trace of the same employee and conversation instead.
    OR (fact.record_origin = 'firestore_history'
      AND NULLIF(fact.turn_id, '') = proof.turn_id AND NULLIF(fact.trace_id, '') = proof.trace_id
      AND (fact.mode IS NULL OR fact.mode IN ('', 'unknown') OR fact.mode = proof.mode)
      AND DATE(fact.answer_ts, '${MONITOR_TIMEZONE}') = DATE(proof.event_ts, '${MONITOR_TIMEZONE}'))
  );

-- A turn belongs to its first valid accepted request, even when a retry falls
-- into a later reporting period. This bounded index reads only identity columns.
CREATE OR REPLACE TABLE FUNCTION `${PROJECT_ID}.${DATASET_ID}.dashboard_turn_index`(
  p_history_start DATE, p_end_date DATE
) AS (
  WITH candidates AS (
    SELECT event_id AS question_event_id, user_id, roster_id, space_id,
      conversation_id, turn_id, question_ts, question_date, is_followup,
      NULLIF(turn_id, '') IS NOT NULL AND NULLIF(conversation_id, '') IS NOT NULL
        AND NULLIF(user_id, '') IS NOT NULL AND NULLIF(roster_id, '') IS NOT NULL
        AND COALESCE(space_id, 'unattributed') IN ('lcs', 'misw') AS has_turn_identity,
      ROW_NUMBER() OVER (
        PARTITION BY COALESCE(space_id, 'unattributed'), user_id, roster_id,
          conversation_id, COALESCE(NULLIF(request_id, ''), event_id)
        ORDER BY question_ts, event_id
      ) AS request_sequence
    FROM `${PROJECT_ID}.${DATASET_ID}.monitor_question_read_facts`
    WHERE question_date BETWEEN p_history_start AND p_end_date
      AND NOT COALESCE(history_identity_pending, FALSE) AND valid_question AND endpoint_class IN ('ask', 'ask_stream')
  ), attempts AS (
    SELECT * FROM candidates WHERE request_sequence = 1
  ), ordered AS (
    SELECT *,
      ROW_NUMBER() OVER (
        PARTITION BY COALESCE(space_id, 'unattributed'), user_id, roster_id, conversation_id, turn_id
        ORDER BY question_ts, question_event_id
      ) AS turn_sequence,
      FIRST_VALUE(is_followup) OVER (
        PARTITION BY COALESCE(space_id, 'unattributed'), user_id, roster_id, conversation_id, turn_id
        ORDER BY question_ts, question_event_id
      ) AS first_is_followup
    FROM attempts
  )
  SELECT question_event_id, user_id, roster_id, COALESCE(space_id, 'unattributed') AS space_id,
    conversation_id, question_ts, question_date,
    has_turn_identity AND NOT COALESCE(first_is_followup, FALSE) AS turn_linked,
    has_turn_identity AND NOT COALESCE(first_is_followup, FALSE) AND turn_sequence = 1 AS is_turn_start
  FROM ordered
);

-- One partition-bounded semantic owner for both the overview and user detail.
-- The answer CTE guarantees at most one answer row per request, so a retry or
-- duplicate terminal event can never multiply a user's question count.
CREATE OR REPLACE TABLE FUNCTION `${PROJECT_ID}.${DATASET_ID}.dashboard_events_v2`(
  p_start_date DATE,
  p_end_date DATE,
  p_run_id STRING
) AS (
  WITH canonical_answers AS (
    SELECT *
    FROM `${PROJECT_ID}.${DATASET_ID}.monitor_answer_read_facts`
    WHERE NOT COALESCE(history_identity_pending, FALSE) AND answer_date BETWEEN DATE_SUB(p_start_date, INTERVAL 1 DAY)
      AND DATE_ADD(p_end_date, INTERVAL 1 DAY)
    QUALIFY ROW_NUMBER() OVER (
      PARTITION BY COALESCE(space_id, 'unattributed'), user_id, roster_id, conversation_id,
        COALESCE(NULLIF(request_id, ''), event_id)
      ORDER BY answer_ts DESC, source_event_ts DESC, event_id DESC
    ) = 1
  ), versioned_questions AS (
    SELECT
      q.*,
      CASE
        WHEN q.record_origin IN ('firestore_history', 'legacy_audit_history')
          THEN COALESCE(NULLIF(q.analytics_contract_version, ''), 'request_spec_analytics_v1')
        ELSE NULLIF(q.analytics_contract_version, '')
      END AS effective_analytics_contract_version,
      COALESCE(
        NULLIF(q.product_resolution_status, ''),
        CASE
          WHEN q.classification_status = 'producer_invalid' THEN 'producer_invalid'
          WHEN q.product_candidate_count IS NULL OR q.product_resolved_count IS NULL THEN NULL
          WHEN q.product_candidate_count = 0 THEN 'not_applicable'
          WHEN q.product_resolved_count = q.product_candidate_count THEN 'resolved'
          WHEN q.product_resolved_count = 0 THEN 'unresolved'
          ELSE 'partially_resolved'
        END
      ) AS effective_product_resolution_status
    FROM `${PROJECT_ID}.${DATASET_ID}.monitor_question_read_facts` q
    WHERE q.question_date BETWEEN p_start_date AND p_end_date
      AND q.endpoint_class IN ('ask', 'ask_stream')
      AND q.valid_question AND NOT COALESCE(q.history_identity_pending, FALSE)
    QUALIFY ROW_NUMBER() OVER (
      PARTITION BY COALESCE(q.space_id, 'unattributed'), q.user_id, q.roster_id, q.conversation_id,
        COALESCE(NULLIF(q.request_id, ''), q.event_id)
      ORDER BY q.question_ts, q.event_id
    ) = 1
  ), classification_owned AS (
    SELECT
      q.*,
      CASE
        WHEN q.record_origin IN ('firestore_history', 'legacy_audit_history') THEN 'unmeasured'
        WHEN q.effective_analytics_contract_version = 'request_spec_analytics_v1'
          AND q.classification_status IN ('classified', 'unclassified') THEN 'measured'
        WHEN q.effective_analytics_contract_version = 'request_spec_analytics_v2'
          AND q.classification_status IN ('classified', 'unclassified')
          AND q.primary_question_category IN (
            'product_information', 'price_product_code', 'comparison_fit_selection',
            'usage_procedure', 'troubleshooting_safety', 'sales_proposal',
            'institution_gpo_market', 'document_search', 'other_general',
            'unclassified'
          )
          AND ARRAY_LENGTH(IFNULL(q.question_categories, [])) > 0
          AND q.primary_question_category IN UNNEST(IFNULL(q.question_categories, []))
          AND NOT EXISTS (
            SELECT 1
            FROM UNNEST(IFNULL(q.question_categories, [])) category
            WHERE category NOT IN (
              'product_information', 'price_product_code', 'comparison_fit_selection',
              'usage_procedure', 'troubleshooting_safety', 'sales_proposal',
              'institution_gpo_market', 'document_search', 'other_general',
              'unclassified'
            )
          )
          AND q.is_multi_intent = (ARRAY_LENGTH(q.question_categories) > 1)
          AND (
            (
              q.classification_status = 'classified'
              AND EXISTS (
                SELECT 1 FROM UNNEST(q.question_categories) category
                WHERE category != 'unclassified'
              )
            )
            OR (
              q.classification_status = 'unclassified'
              AND NOT EXISTS (
                SELECT 1 FROM UNNEST(q.question_categories) category
                WHERE category != 'unclassified'
              )
            )
          )
          AND NOT EXISTS (
            SELECT 1
            FROM UNNEST(IFNULL(q.classification_reason_codes, [])) reason
            WHERE reason IN ('invalid_question_category', 'request_spec_unavailable')
          ) THEN 'measured'
        ELSE 'unmeasured'
      END AS classification_measurement_state
    FROM versioned_questions q
  ), axis_owned_questions AS (
    SELECT
      q.*,
      CASE
        WHEN q.record_origin IN ('firestore_history', 'legacy_audit_history') THEN 'unmeasured'
        WHEN q.effective_analytics_contract_version = 'request_spec_analytics_v1'
          AND q.classification_measurement_state = 'measured'
          AND IFNULL(ARRAY_LENGTH(q.analytics_tasks), 0) > 0 THEN 'measured'
        WHEN q.effective_analytics_contract_version = 'request_spec_analytics_v2'
          AND IFNULL(ARRAY_LENGTH(q.analytics_tasks), 0) > 0
          AND NOT EXISTS (
            SELECT 1
            FROM UNNEST(IFNULL(q.analytics_tasks, [])) task
            WHERE task NOT IN (
              'fact_lookup', 'explanation', 'comparison_selection',
              'procedure_guidance', 'troubleshooting', 'content_creation',
              'source_retrieval', 'market_research', 'other', 'unclassified'
            )
          )
          AND NOT EXISTS (
            SELECT 1
            FROM UNNEST(IFNULL(q.classification_reason_codes, [])) reason
            WHERE reason IN ('invalid_analytics_task', 'request_spec_unavailable')
          ) THEN 'measured'
        ELSE 'unmeasured'
      END AS task_measurement_state,
      CASE
        WHEN q.record_origin IN ('firestore_history', 'legacy_audit_history') THEN 'unmeasured'
        WHEN q.product_candidate_count IS NULL OR q.product_resolved_count IS NULL
          OR q.product_candidate_count < 0 OR q.product_resolved_count < 0
          OR q.product_resolved_count > q.product_candidate_count THEN 'unmeasured'
        WHEN q.effective_analytics_contract_version = 'request_spec_analytics_v1'
          AND q.classification_status != 'producer_invalid' THEN 'measured'
        WHEN q.effective_analytics_contract_version = 'request_spec_analytics_v2'
          AND ARRAY_LENGTH(IFNULL(q.product_keys, []))
            = ARRAY_LENGTH(IFNULL(q.product_names, []))
          AND ARRAY_LENGTH(IFNULL(q.product_keys, [])) <= q.product_resolved_count
          AND (
            (
              NULLIF(q.primary_product_key, '') IS NULL
              AND NULLIF(q.primary_product_name, '') IS NULL
            )
            OR EXISTS (
              SELECT 1
              FROM UNNEST(IFNULL(q.product_keys, [])) product_key WITH OFFSET position
              WHERE product_key = q.primary_product_key
                AND q.product_names[SAFE_OFFSET(position)] = q.primary_product_name
            )
          )
          AND (
            (
              q.effective_product_resolution_status = 'not_applicable'
              AND q.product_candidate_count = 0
              AND q.product_resolved_count = 0
              AND ARRAY_LENGTH(IFNULL(q.product_keys, [])) = 0
              AND ARRAY_LENGTH(IFNULL(q.product_resolution_reason_codes, [])) = 0
            )
            OR (
              q.effective_product_resolution_status = 'resolved'
              AND q.product_candidate_count > 0
              AND q.product_resolved_count = q.product_candidate_count
              AND ARRAY_LENGTH(IFNULL(q.product_resolution_reason_codes, [])) = 0
            )
            OR (
              q.effective_product_resolution_status = 'partially_resolved'
              AND q.product_resolved_count > 0
              AND q.product_resolved_count < q.product_candidate_count
            )
            OR (
              q.effective_product_resolution_status = 'unresolved'
              AND q.product_candidate_count > 0
              AND q.product_resolved_count = 0
              AND ARRAY_LENGTH(IFNULL(q.product_keys, [])) = 0
            )
          ) THEN 'measured'
        ELSE 'unmeasured'
      END AS product_measurement_state
    FROM classification_owned q
  )
  SELECT
    q.event_id AS question_event_id,
    q.question_ts,
    q.question_date,
    q.roster_id,
    q.request_id,
    q.user_id,
    COALESCE(q.space_id, 'unattributed') AS space_id,
    q.conversation_id,
    q.turn_id,
    scope.area_key,
    scope.area,
    scope.role,
    scope.department,
    q.valid_question,
    q.mode,
    q.device_class,
    q.primary_question_category,
    q.question_categories,
    q.classification_status,
    q.effective_analytics_contract_version AS analytics_contract_version,
    IFNULL(q.classification_reason_codes, []) AS classification_reason_codes,
    q.classification_measurement_state,
    q.is_multi_intent,
    q.analytics_tasks,
    q.task_measurement_state,
    q.primary_product_key,
    q.primary_product_name,
    q.product_keys,
    q.product_names,
    q.product_candidate_count,
    q.product_resolved_count,
    q.effective_product_resolution_status AS product_resolution_status,
    IFNULL(q.product_resolution_reason_codes, []) AS product_resolution_reason_codes,
    q.product_measurement_state,
    q.record_origin,
    q.measurement_profile AS question_measurement_profile,
    CASE WHEN q.receipt_failure IN ('failed', 'cancelled') THEN answer.complete_delivery IS NOT TRUE
      ELSE answer.measurement_available END AS measurement_available,
    CASE WHEN q.receipt_failure IN ('failed', 'cancelled') THEN IF(answer.complete_delivery IS TRUE, NULL, FALSE)
      ELSE answer.complete_delivery END AS complete_delivery,
    CASE WHEN q.receipt_failure IN ('failed', 'cancelled') THEN IF(answer.complete_delivery IS TRUE,
      'conflicting_terminal_outcomes', q.receipt_failure) ELSE answer.primary_failure_reason END AS primary_failure_reason,
    answer.total_latency_ms,
    IFNULL(answer.latency_evidence IN ('canonical_duration', 'terminal_duration'),
      answer.record_origin = 'canonical_event') AND answer.total_latency_ms > 0 AS latency_verified,
    IF(q.receipt_failure IN ('failed', 'cancelled'), 'terminal_outcome', answer.measurement_profile) AS answer_measurement_profile
  FROM axis_owned_questions q
  LEFT JOIN canonical_answers answer
    ON q.request_id IS NOT NULL
    AND q.request_id != ''
    AND q.request_id = answer.request_id
    AND q.user_id = answer.user_id AND q.roster_id = answer.roster_id
    AND (NULLIF(q.trace_id, '') IS NULL OR NULLIF(answer.trace_id, '') IS NULL OR q.trace_id = answer.trace_id)
    AND (NULLIF(q.turn_id, '') IS NULL OR NULLIF(answer.turn_id, '') IS NULL OR q.turn_id = answer.turn_id)
    AND q.conversation_id = answer.conversation_id
    AND COALESCE(q.space_id, 'unattributed') = COALESCE(answer.space_id, 'unattributed')
    AND answer.answer_date BETWEEN DATE_SUB(q.question_date, INTERVAL 1 DAY)
      AND DATE_ADD(q.question_date, INTERVAL 1 DAY)
  LEFT JOIN `${PROJECT_ID}.${DATASET_ID}.user_scope` scope
    ON q.roster_id = scope.roster_id
    AND scope.snapshot_run_id = p_run_id
);

-- The current USER_MAP roster reads the same question fact owner directly.
-- No user_daily copy is maintained, so a stale aggregate cannot disagree with
-- the overview or hide historical last-use timestamps.
CREATE OR REPLACE TABLE FUNCTION `${PROJECT_ID}.${DATASET_ID}.dashboard_user_list_v2`(
  p_history_start DATE,
  p_as_of TIMESTAMP,
  p_run_id STRING
) AS (
  WITH current_scope AS (
    SELECT *
    FROM `${PROJECT_ID}.${DATASET_ID}.user_scope`
    WHERE snapshot_run_id = p_run_id
      AND is_active = TRUE AND user_map_scope_enabled = TRUE
  ), publication AS (
    -- v2 never wrote the new column. v3/v4 stamp each row in their atomic snapshot.
    -- This stays bound to the requested run even after the hourly pointer advances.
    SELECT CASE
      WHEN COUNTIF(COALESCE(snapshot_scope_policy_version, 'summary_department_v2') != 'summary_department_v2') = 0 THEN TRUE
      WHEN COUNTIF(COALESCE(snapshot_scope_policy_version, '') != 'summary_department_v3') = 0 THEN FALSE
      WHEN COUNTIF(COALESCE(snapshot_scope_policy_version, '') != 'summary_department_v4') = 0 THEN FALSE
      ELSE ERROR('Mixed or unsupported Monitor roster snapshot policy')
    END AS use_previous_count
    FROM current_scope
  ), question_facts AS (
    -- The running v2 web already publishes an accepted-request count in this field.
    -- Keep that exact contract while the current frozen roster was published by v2.
    SELECT roster_id, question_date, question_ts, TRUE AS is_turn_start
    FROM `${PROJECT_ID}.${DATASET_ID}.question_events`, publication
    WHERE use_previous_count AND question_date BETWEEN p_history_start AND DATE(p_as_of, '${MONITOR_TIMEZONE}')
      AND question_ts < p_as_of AND valid_question AND endpoint_class IN ('ask', 'ask_stream')
    UNION ALL
    SELECT roster_id, question_date, question_ts, is_turn_start
    FROM `${PROJECT_ID}.${DATASET_ID}.dashboard_turn_index`(
      p_history_start, DATE(p_as_of, '${MONITOR_TIMEZONE}')
    ), publication
    WHERE NOT use_previous_count AND question_ts < p_as_of
  ), metrics AS (
    SELECT
      roster_id,
      MAX(question_ts) AS last_active_at,
      COUNT(DISTINCT IF(question_date >= DATE_SUB(DATE(p_as_of, '${MONITOR_TIMEZONE}'), INTERVAL 6 DAY), question_date, NULL)) AS active_days_7,
      COUNTIF(is_turn_start AND question_date >= DATE_SUB(DATE(p_as_of, '${MONITOR_TIMEZONE}'), INTERVAL 6 DAY)) AS user_message_count_7
    FROM question_facts
    GROUP BY roster_id
  )
  SELECT
    scope.roster_id,
    scope.area_key,
    scope.area,
    scope.role,
    scope.department,
    metrics.last_active_at,
    COALESCE(metrics.active_days_7, 0) AS active_days_7,
    COALESCE(metrics.user_message_count_7, 0) AS user_message_count_7
  FROM current_scope scope
  LEFT JOIN metrics USING (roster_id)
);
