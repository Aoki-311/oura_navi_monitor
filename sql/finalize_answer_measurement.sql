-- A stored terminal assistant and its exact accepted receipt may supply missing
-- persistence evidence after canonical and historical arrivals in either order.
CREATE TEMP TABLE _stored_answer_receipts AS
WITH evidence AS (
  SELECT event_id, user_id, roster_id, conversation_id, message_id, request_id, trace_id, turn_id, space_id, mode,
    answer_date, assistant_error_present
  FROM _admitted_persistence_replay
  WHERE turn_receipt_verified AND mode_evidence_exact AND message_persisted IS TRUE
  UNION DISTINCT
  SELECT event_id, user_id, roster_id, conversation_id, message_id, request_id, trace_id, turn_id, space_id, mode,
    answer_date, assistant_error_present
  FROM UNNEST(@attempt_evidence)
  WHERE family = 'answer' AND turn_receipt_verified AND message_persisted IS TRUE
)
SELECT proof.* FROM evidence proof JOIN _run_scope_by_user scope
  ON proof.user_id = scope.user_id AND proof.roster_id = scope.roster_id AND scope.roster_match_count = 1
WHERE NULLIF(proof.message_id, '') IS NOT NULL AND NULLIF(proof.turn_id, '') IS NOT NULL
  AND proof.assistant_error_present IS NOT NULL
QUALIFY COUNT(*) OVER (PARTITION BY event_id) = 1;

IF EXISTS (SELECT 1 FROM _stored_answer_receipts) THEN
  SET affected_answer_partition_start = LEAST(affected_answer_partition_start,
    DATE_SUB((SELECT MIN(answer_date) FROM _stored_answer_receipts), INTERVAL 1 DAY));
  SET affected_answer_partition_end = GREATEST(affected_answer_partition_end,
    DATE_ADD((SELECT MAX(answer_date) FROM _stored_answer_receipts), INTERVAL 1 DAY));

  CREATE TEMP TABLE _matched_stored_answers AS
  SELECT answer.event_id, answer.answer_date, answer.space_id, answer.user_id, answer.roster_id,
    answer.conversation_id, answer.request_id, proof.assistant_error_present
  FROM `${PROJECT_ID}.${DATASET_ID}.answer_events` answer JOIN _stored_answer_receipts proof
    ON answer.event_id = proof.event_id AND answer.user_id = proof.user_id AND answer.roster_id = proof.roster_id
    AND answer.conversation_id = proof.conversation_id AND answer.request_id = proof.request_id
    AND answer.message_id = proof.message_id AND answer.turn_id = proof.turn_id
    AND (answer.space_id = proof.space_id OR (answer.space_id = 'lcs' AND proof.space_id = 'unattributed'))
  WHERE answer.record_origin = 'canonical_event' AND answer.space_id IN ('lcs', 'misw')
    AND answer.answer_date BETWEEN affected_answer_partition_start AND affected_answer_partition_end
    AND answer.answer_date BETWEEN DATE_SUB(proof.answer_date, INTERVAL 1 DAY) AND DATE_ADD(proof.answer_date, INTERVAL 1 DAY)
    AND (NULLIF(answer.trace_id, '') IS NULL OR NULLIF(proof.trace_id, '') IS NULL OR answer.trace_id = proof.trace_id)
    AND (COALESCE(answer.mode, '') NOT IN ('internal','websearch','standard')
      OR COALESCE(proof.mode, '') NOT IN ('internal','websearch','standard') OR answer.mode = proof.mode)
    AND answer.message_persisted IS NOT FALSE
    AND (answer.assistant_error_present IS NULL OR answer.assistant_error_present = proof.assistant_error_present)
    AND (answer.message_persisted IS NULL OR answer.assistant_error_present IS NULL);

  UPDATE `${PROJECT_ID}.${DATASET_ID}.answer_events` answer
  SET persistence_evidence = IF(answer.message_persisted IS NULL, 'stored_assistant', answer.persistence_evidence),
    message_persisted = TRUE, assistant_error_present = proof.assistant_error_present
  FROM _matched_stored_answers proof
  WHERE answer.event_id = proof.event_id AND answer.answer_date = proof.answer_date
    AND answer.user_id = proof.user_id AND answer.roster_id = proof.roster_id AND answer.space_id = proof.space_id
    AND answer.answer_date BETWEEN affected_answer_partition_start AND affected_answer_partition_end;

  INSERT INTO _run_affected_request_ids (space_id, user_id, conversation_id, request_id)
  SELECT DISTINCT space_id, user_id, conversation_id, request_id FROM _matched_stored_answers;
END IF;

-- One official complete-delivery owner and one failure priority.
UPDATE `${PROJECT_ID}.${DATASET_ID}.answer_events` answer
SET
  measurement_available = CASE
    WHEN terminal IN ('error', 'cancelled') OR runtime_status IN ('failed', 'cancelled') THEN TRUE
    WHEN terminal IS NOT NULL AND terminal != 'final' THEN TRUE
    WHEN message_persisted = FALSE OR (assistant_error_present = TRUE
      AND COALESCE(persistence_evidence, '') != 'legacy_true_conflicting_false') THEN TRUE
    WHEN COALESCE(writer_error_code, '') != '' THEN TRUE
    WHEN system_fault_count > 0 OR omitted_demand_count > 0 OR partial_demand_count > 0 THEN TRUE
    WHEN persistence_evidence = 'legacy_true_conflicting_false' THEN FALSE
    WHEN terminal IS NULL OR runtime_status IS NULL OR demand_total IS NULL OR demand_total = 0
      OR partial_demand_count IS NULL OR omitted_demand_count IS NULL OR system_fault_count IS NULL
      OR message_persisted IS NULL OR assistant_error_present IS NULL THEN FALSE
    ELSE TRUE END,
  complete_delivery = terminal = 'final' AND runtime_status = 'completed' AND demand_total > 0
    AND partial_demand_count = 0 AND omitted_demand_count = 0 AND system_fault_count = 0
    AND IF(persistence_evidence = 'legacy_true_conflicting_false', NULL, message_persisted = TRUE AND assistant_error_present = FALSE)
    AND COALESCE(writer_error_code, '') = '',
  primary_failure_reason = CASE
    WHEN terminal IN ('error', 'cancelled') OR runtime_status IN ('failed', 'cancelled') THEN 'stream_failed'
    WHEN terminal IS NOT NULL AND terminal != 'final' THEN 'not_final'
    WHEN message_persisted = FALSE THEN 'not_persisted'
    WHEN assistant_error_present = TRUE AND COALESCE(persistence_evidence, '') != 'legacy_true_conflicting_false' THEN 'assistant_error'
    WHEN COALESCE(writer_error_code, '') != '' THEN 'writer_error'
    WHEN system_fault_count > 0 THEN 'system_fault'
    WHEN omitted_demand_count > 0 THEN 'demand_omitted'
    WHEN partial_demand_count > 0 THEN 'demand_partial'
    WHEN persistence_evidence = 'legacy_true_conflicting_false' THEN 'measurement_missing'
    WHEN terminal IS NULL OR runtime_status IS NULL OR demand_total IS NULL OR demand_total = 0
      OR partial_demand_count IS NULL OR omitted_demand_count IS NULL OR system_fault_count IS NULL
      OR message_persisted IS NULL OR assistant_error_present IS NULL THEN 'measurement_missing'
    ELSE NULL END,
  materialized_at = CURRENT_TIMESTAMP()
WHERE answer.answer_date BETWEEN affected_answer_partition_start AND affected_answer_partition_end
  AND EXISTS (
    SELECT 1 FROM _run_affected_request_ids affected
    WHERE affected.request_id = answer.request_id AND affected.user_id = answer.user_id
      AND affected.conversation_id = answer.conversation_id
      AND affected.space_id = COALESCE(answer.space_id, 'unattributed')
  );
