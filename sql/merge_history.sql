-- Required parameters: @history_partition_date plus @history_questions,
-- @history_answers, @history_conversations, and @history_citations. The scalar
-- date is an explicit target-table partition bound; relying only on a source
-- field equality does not satisfy BigQuery require_partition_filter.
-- This one-time compiler writes the same canonical facts as the incremental
-- owner; it creates no second table.

MERGE `${PROJECT_ID}.${DATASET_ID}.question_events` target
USING UNNEST(@history_questions) source
ON target.event_id = source.event_id
  AND target.question_date = source.question_date
  AND target.question_date = @history_partition_date
WHEN MATCHED AND (
  (NULLIF(target.user_id, '') IS NOT NULL AND NULLIF(source.user_id, '') IS NOT NULL AND target.user_id != source.user_id)
  OR (NULLIF(target.roster_id, '') IS NOT NULL AND NULLIF(source.roster_id, '') IS NOT NULL AND target.roster_id != source.roster_id)
  OR (NULLIF(target.conversation_id, '') IS NOT NULL AND NULLIF(source.conversation_id, '') IS NOT NULL AND target.conversation_id != source.conversation_id)
  OR (NULLIF(target.turn_id, '') IS NOT NULL AND NULLIF(source.turn_id, '') IS NOT NULL AND target.turn_id != source.turn_id)
  OR (COALESCE(target.space_id, '') = 'misw') != (COALESCE(source.space_id, '') = 'misw')
) THEN UPDATE SET event_id = ERROR('existing fact contradicts source identity')
WHEN MATCHED AND source.mode_evidence_exact IS TRUE
  AND target.mode IN ('internal', 'websearch', 'standard') AND source.mode IN ('internal', 'websearch', 'standard')
  AND target.mode != source.mode THEN UPDATE SET mode = ERROR('conflicting verified mode evidence')
WHEN MATCHED AND target.record_origin = 'canonical_event'
  AND source.mode_evidence_exact IS TRUE
  AND ((COALESCE(target.mode, '') NOT IN ('internal', 'websearch', 'standard')
    AND source.mode IN ('internal', 'websearch', 'standard'))
    OR (source.turn_receipt_verified AND NULLIF(target.turn_id, '') IS NULL AND NULLIF(source.turn_id, '') IS NOT NULL)
    OR (target.is_followup IS NULL AND source.is_followup IS NOT NULL)
    OR (target.receipt_failure IS NULL AND source.receipt_failure IN ('failed', 'cancelled')))
  AND target.user_id = source.user_id AND target.roster_id = source.roster_id
  AND target.conversation_id = source.conversation_id AND target.request_id = source.request_id
  AND (NULLIF(target.turn_id, '') IS NULL OR target.turn_id = source.turn_id)
  AND (NULLIF(target.trace_id, '') IS NULL OR NULLIF(source.trace_id, '') IS NULL OR target.trace_id = source.trace_id)
  AND (NULLIF(target.message_id, '') = source.message_id OR (
    NULLIF(target.message_id, '') IS NULL AND NULLIF(target.turn_id, '') = source.turn_id))
  AND target.space_id IN ('lcs', 'misw')
  AND (target.space_id = source.space_id OR (target.space_id = 'lcs' AND source.space_id = 'unattributed' AND source.turn_receipt_verified))
THEN UPDATE SET
  turn_id = IF(source.turn_receipt_verified AND NULLIF(target.turn_id, '') IS NULL,
      COALESCE(NULLIF(source.turn_id, ''), target.turn_id), target.turn_id),
  mode = IF(source.mode IN ('internal', 'websearch', 'standard'), source.mode, target.mode),
  is_followup = COALESCE(target.is_followup, source.is_followup),
  receipt_failure = COALESCE(target.receipt_failure, source.receipt_failure)
WHEN MATCHED AND target.record_origin IN ('firestore_history', 'legacy_audit_history') THEN UPDATE SET
  user_message_id = COALESCE(source.user_message_id, target.user_message_id),
  is_followup = COALESCE(source.is_followup, target.is_followup),
  receipt_failure = COALESCE(source.receipt_failure, target.receipt_failure),
  space_id = IF((COALESCE(target.space_id, '') = 'misw') = (COALESCE(source.space_id, '') = 'misw'),
    COALESCE(NULLIF(source.space_id, 'unattributed'), target.space_id, 'unattributed'), ERROR('history business space conflict')),
  question_ts = source.question_ts,
  user_id = source.user_id,
  roster_id = source.roster_id,
  request_id = source.request_id,
  trace_id = NULLIF(source.trace_id, ''),
  conversation_id = source.conversation_id,
  turn_id = COALESCE(NULLIF(target.turn_id, ''), NULLIF(source.turn_id, '')),
  message_id = source.message_id,
  mode = CASE
    WHEN source.mode IN ('internal', 'websearch', 'standard') AND target.mode IN ('internal', 'websearch', 'standard')
      AND source.mode != target.mode THEN ERROR('conflicting historical mode evidence')
    WHEN source.mode IN ('internal', 'websearch', 'standard') THEN source.mode
    ELSE COALESCE(target.mode, 'unknown') END,
  device_class = NULLIF(source.device_class, ''),
  attachment_count = source.attachment_count,
  producer_revision = NULLIF(source.producer_revision, ''),
  producer_git_sha = NULLIF(source.producer_git_sha, ''),
  primary_question_category = source.question_category,
  question_categories = [source.question_category],
  classification_status = source.classification_status,
  analytics_tasks = ARRAY<STRING>[],
  record_origin = source.record_origin,
  measurement_profile = source.measurement_profile,
  source_event_ts = source.question_ts,
  materialized_at = CURRENT_TIMESTAMP()
WHEN NOT MATCHED THEN INSERT (
  user_message_id, is_followup, receipt_failure, space_id,
  event_id, question_ts, question_date, user_id, roster_id, request_id, trace_id,
  conversation_id, turn_id, message_id, mode, device_class, endpoint_class,
  valid_question, attachment_count, primary_question_category,
  question_categories, classification_status, is_multi_intent, analytics_tasks,
  primary_product_key, primary_product_name, product_keys, product_names,
  product_candidate_count, product_resolved_count, producer_revision,
  producer_git_sha, record_origin, measurement_profile, source_event_ts,
  materialized_at
) VALUES (
  source.user_message_id, source.is_followup, source.receipt_failure, COALESCE(source.space_id, 'unattributed'),
  source.event_id, source.question_ts, source.question_date, source.user_id,
  source.roster_id, source.request_id, NULLIF(source.trace_id, ''),
  source.conversation_id, NULLIF(source.turn_id, ''), source.message_id,
  NULLIF(source.mode, ''), NULLIF(source.device_class, ''), 'ask_stream', TRUE,
  source.attachment_count, source.question_category, [source.question_category],
  source.classification_status,
  FALSE, ARRAY<STRING>[], NULL, NULL, [], [], 0, 0,
  NULLIF(source.producer_revision, ''), NULLIF(source.producer_git_sha, ''),
  source.record_origin, source.measurement_profile, source.question_ts,
  CURRENT_TIMESTAMP()
);

MERGE `${PROJECT_ID}.${DATASET_ID}.answer_events` target
USING UNNEST(@history_answers) source
ON target.event_id = source.event_id
  AND target.answer_date = source.answer_date
  AND target.answer_date = @history_partition_date
WHEN MATCHED AND (
  (NULLIF(target.user_id, '') IS NOT NULL AND NULLIF(source.user_id, '') IS NOT NULL AND target.user_id != source.user_id)
  OR (NULLIF(target.roster_id, '') IS NOT NULL AND NULLIF(source.roster_id, '') IS NOT NULL AND target.roster_id != source.roster_id)
  OR (NULLIF(target.conversation_id, '') IS NOT NULL AND NULLIF(source.conversation_id, '') IS NOT NULL AND target.conversation_id != source.conversation_id)
  OR (NULLIF(target.turn_id, '') IS NOT NULL AND NULLIF(source.turn_id, '') IS NOT NULL AND target.turn_id != source.turn_id)
  OR (COALESCE(target.space_id, '') = 'misw') != (COALESCE(source.space_id, '') = 'misw')
) THEN UPDATE SET event_id = ERROR('existing fact contradicts source identity')
WHEN MATCHED AND source.mode_evidence_exact IS TRUE
  AND target.mode IN ('internal', 'websearch', 'standard') AND source.mode IN ('internal', 'websearch', 'standard')
  AND target.mode != source.mode THEN UPDATE SET mode = ERROR('conflicting verified mode evidence')
WHEN MATCHED AND target.record_origin = 'canonical_event'
  AND source.mode_evidence_exact IS TRUE
  AND ((COALESCE(target.mode, '') NOT IN ('internal', 'websearch', 'standard') AND source.mode IN ('internal', 'websearch', 'standard'))
    OR (source.turn_receipt_verified AND NULLIF(target.turn_id, '') IS NULL AND NULLIF(source.turn_id, '') IS NOT NULL))
  AND target.user_id = source.user_id AND target.roster_id = source.roster_id
  AND target.conversation_id = source.conversation_id AND target.request_id = source.request_id
  AND (NULLIF(target.turn_id, '') IS NULL OR target.turn_id = source.turn_id)
  AND (NULLIF(target.trace_id, '') IS NULL OR NULLIF(source.trace_id, '') IS NULL OR target.trace_id = source.trace_id)
  AND (NULLIF(target.message_id, '') = source.message_id OR (
    NULLIF(target.message_id, '') IS NULL AND NULLIF(target.turn_id, '') = source.turn_id))
  AND target.space_id IN ('lcs', 'misw')
  AND (target.space_id = source.space_id OR (target.space_id = 'lcs' AND source.space_id = 'unattributed' AND source.turn_receipt_verified))
THEN UPDATE SET
  turn_id = IF(source.turn_receipt_verified AND NULLIF(target.turn_id, '') IS NULL,
      COALESCE(NULLIF(source.turn_id, ''), target.turn_id), target.turn_id),
  mode = IF(source.mode IN ('internal', 'websearch', 'standard'), source.mode, target.mode)
WHEN MATCHED AND target.record_origin IN ('firestore_history', 'legacy_audit_history') THEN UPDATE SET
  space_id = IF((COALESCE(target.space_id, '') = 'misw') = (COALESCE(source.space_id, '') = 'misw'),
    COALESCE(NULLIF(source.space_id, 'unattributed'), target.space_id, 'unattributed'), ERROR('history business space conflict')),
  answer_ts = source.answer_ts,
  user_id = source.user_id,
  roster_id = source.roster_id,
  request_id = source.request_id,
  trace_id = NULLIF(source.trace_id, ''),
  conversation_id = source.conversation_id,
  turn_id = COALESCE(NULLIF(target.turn_id, ''), NULLIF(source.turn_id, '')),
  message_id = source.message_id,
  mode = CASE
    WHEN source.mode IN ('internal', 'websearch', 'standard') AND target.mode IN ('internal', 'websearch', 'standard')
      AND source.mode != target.mode THEN ERROR('conflicting historical mode evidence')
    WHEN source.mode IN ('internal', 'websearch', 'standard') THEN source.mode
    ELSE COALESCE(target.mode, 'unknown') END,
  device_class = NULLIF(source.device_class, ''),
  terminal = NULLIF(source.terminal, ''),
  runtime_status = NULLIF(source.runtime_status, ''),
  failure_code = NULLIF(source.failure_code, ''),
  analytics_tasks = ARRAY<STRING>[],
  demand_total = source.demand_total,
  delivered_demand_count = source.delivered_demand_count,
  partial_demand_count = source.partial_demand_count,
  omitted_demand_count = source.omitted_demand_count,
  system_fault_count = source.system_fault_count,
  total_latency_ms = source.total_latency_ms,
  latency_evidence = source.latency_evidence,
  stage_latency_ms = SAFE.PARSE_JSON(NULLIF(source.stage_latency_json, '')),
  writer_error_code = NULLIF(source.writer_error_code, ''),
  message_persisted = source.message_persisted,
  assistant_error_present = source.assistant_error_present,
  measurement_available = source.measurement_available,
  complete_delivery = source.complete_delivery,
  primary_failure_reason = NULLIF(source.primary_failure_reason, ''),
  revision_name = NULLIF(source.revision_name, ''),
  git_sha = NULLIF(source.git_sha, ''),
  record_origin = source.record_origin,
  measurement_profile = source.measurement_profile,
  source_event_ts = source.answer_ts,
  materialized_at = CURRENT_TIMESTAMP()
WHEN NOT MATCHED THEN INSERT (
  space_id,
  event_id, answer_ts, answer_date, user_id, roster_id, request_id, trace_id,
  conversation_id, turn_id, message_id, mode, device_class, terminal,
  runtime_status, failure_code, primary_question_category, question_categories,
  classification_status, is_multi_intent, analytics_tasks,
  product_candidate_count, product_resolved_count, demand_total,
  delivered_demand_count, partial_demand_count, omitted_demand_count,
  system_fault_count, total_latency_ms, latency_evidence, stage_latency_ms, writer_error_code,
  message_persisted, assistant_error_present, measurement_available,
  complete_delivery, primary_failure_reason, revision_name, git_sha,
  record_origin, measurement_profile, source_event_ts, materialized_at
) VALUES (
  COALESCE(source.space_id, 'unattributed'),
  source.event_id, source.answer_ts, source.answer_date, source.user_id,
  source.roster_id, source.request_id, NULLIF(source.trace_id, ''),
  source.conversation_id, NULLIF(source.turn_id, ''), source.message_id,
  NULLIF(source.mode, ''), NULLIF(source.device_class, ''),
  NULLIF(source.terminal, ''), NULLIF(source.runtime_status, ''),
  NULLIF(source.failure_code, ''), 'unclassified', ['unclassified'],
  'not_measured', FALSE, ARRAY<STRING>[], 0, 0, source.demand_total,
  source.delivered_demand_count, source.partial_demand_count,
  source.omitted_demand_count, source.system_fault_count,
  source.total_latency_ms, source.latency_evidence, SAFE.PARSE_JSON(NULLIF(source.stage_latency_json, '')),
  NULLIF(source.writer_error_code, ''), source.message_persisted,
  source.assistant_error_present,
  source.measurement_available, source.complete_delivery,
  NULLIF(source.primary_failure_reason, ''), NULLIF(source.revision_name, ''),
  NULLIF(source.git_sha, ''), source.record_origin, source.measurement_profile,
  source.answer_ts, CURRENT_TIMESTAMP()
);

MERGE `${PROJECT_ID}.${DATASET_ID}.conversation_events` target
USING UNNEST(@history_conversations) source
ON target.event_id = source.event_id
  -- The same stable conversation can already live in an earlier partition.
  AND target.updated_date BETWEEN DATE '0001-01-01' AND DATE '9999-12-31'
WHEN MATCHED AND (
  (NULLIF(target.user_id, '') IS NOT NULL AND NULLIF(source.user_id, '') IS NOT NULL AND target.user_id != source.user_id)
  OR (NULLIF(target.roster_id, '') IS NOT NULL AND NULLIF(source.roster_id, '') IS NOT NULL AND target.roster_id != source.roster_id)
  OR (NULLIF(target.conversation_id, '') IS NOT NULL AND NULLIF(source.conversation_id, '') IS NOT NULL AND target.conversation_id != source.conversation_id)
  OR (COALESCE(target.space_id, '') = 'misw') != (COALESCE(source.space_id, '') = 'misw')
) THEN UPDATE SET event_id = ERROR('existing fact contradicts source identity')
WHEN MATCHED AND source.source_event_ts >= target.source_event_ts THEN UPDATE SET
  updated_date = source.updated_date,
  space_id = IF((COALESCE(target.space_id, '') = 'misw') = (COALESCE(source.space_id, '') = 'misw'),
    COALESCE(NULLIF(source.space_id, 'unattributed'), target.space_id, 'unattributed'), ERROR('history business space conflict')),
  conversation_id = source.conversation_id, user_id = source.user_id,
  roster_id = source.roster_id, first_active_at = source.first_active_at,
  last_active_at = source.last_active_at,
  user_message_count = source.user_message_count,
  assistant_message_count = source.assistant_message_count,
  followup_count = source.followup_count, active_days = source.active_days,
  primary_mode = source.primary_mode, status = source.status,
  source_event_ts = source.source_event_ts,
  materialized_at = CURRENT_TIMESTAMP()
WHEN NOT MATCHED THEN INSERT (
  space_id,
  event_id, conversation_id, user_id, roster_id, first_active_at,
  last_active_at, updated_date, user_message_count, assistant_message_count,
  followup_count, active_days, primary_mode, status, source_event_ts,
  materialized_at
) VALUES (
  COALESCE(source.space_id, 'unattributed'),
  source.event_id, source.conversation_id, source.user_id, source.roster_id,
  source.first_active_at, source.last_active_at, source.updated_date,
  source.user_message_count, source.assistant_message_count,
  source.followup_count, source.active_days, source.primary_mode, source.status,
  source.source_event_ts, source.materialized_at
);

MERGE `${PROJECT_ID}.${DATASET_ID}.citation_events` target
USING UNNEST(@history_citations) source
ON target.event_id = source.event_id
  AND target.answer_date = source.answer_date
  AND target.answer_date = @history_partition_date
WHEN MATCHED AND (
  (NULLIF(target.user_id, '') IS NOT NULL AND NULLIF(source.user_id, '') IS NOT NULL AND target.user_id != source.user_id)
  OR (NULLIF(target.roster_id, '') IS NOT NULL AND NULLIF(source.roster_id, '') IS NOT NULL AND target.roster_id != source.roster_id)
  OR (NULLIF(target.message_id, '') IS NOT NULL AND NULLIF(source.message_id, '') IS NOT NULL AND target.message_id != source.message_id)
  OR (COALESCE(target.space_id, '') = 'misw') != (COALESCE(source.space_id, '') = 'misw')
) THEN UPDATE SET event_id = ERROR('existing fact contradicts source identity')
WHEN MATCHED THEN UPDATE SET
  space_id = IF((COALESCE(target.space_id, '') = 'misw') = (COALESCE(source.space_id, '') = 'misw'),
    COALESCE(NULLIF(source.space_id, 'unattributed'), target.space_id, 'unattributed'), ERROR('history business space conflict')),
  answer_event_id = source.answer_event_id, answer_ts = source.answer_ts,
  user_id = source.user_id, roster_id = source.roster_id,
  message_id = source.message_id, citation_order = source.citation_order,
  source_type = source.source_type, source_system = source.source_system,
  document_key = source.document_key, display_title = source.display_title,
  page_number = source.page_number, access_status = source.access_status,
  trust_tier = source.trust_tier,
  primary_product_key = source.primary_product_key,
  source_event_ts = source.source_event_ts,
  materialized_at = CURRENT_TIMESTAMP()
WHEN NOT MATCHED THEN INSERT (
  space_id,
  event_id, answer_event_id, answer_ts, answer_date, user_id, roster_id,
  message_id, citation_order, source_type, source_system, document_key,
  display_title, page_number, access_status, trust_tier,
  primary_product_key, source_event_ts, materialized_at
) VALUES (
  COALESCE(source.space_id, 'unattributed'),
  source.event_id, source.answer_event_id, source.answer_ts,
  source.answer_date, source.user_id, source.roster_id, source.message_id,
  source.citation_order, source.source_type, source.source_system,
  source.document_key, source.display_title, source.page_number,
  source.access_status, source.trust_tier, source.primary_product_key,
  source.source_event_ts, source.materialized_at
);
