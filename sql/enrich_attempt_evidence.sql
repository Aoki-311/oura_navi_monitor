-- Apply only per-request evidence from conversations changed in this refresh.
-- The roster, source space and accepted message have already passed the Firestore
-- resolver. Recheck them against the materialized fact inside the publication.
IF EXISTS (SELECT 1 FROM UNNEST(@attempt_evidence)) THEN
  CREATE TEMP TABLE _accepted_attempt_evidence AS
  SELECT proof.* FROM UNNEST(@attempt_evidence) proof
  JOIN _run_scope_by_user scope
    ON scope.user_id = proof.user_id AND scope.roster_id = proof.roster_id AND scope.roster_match_count = 1
  WHERE (proof.space_id IN ('lcs', 'misw') OR (proof.space_id = 'unattributed' AND proof.turn_receipt_verified))
    AND NULLIF(proof.request_id, '') IS NOT NULL
  QUALIFY COUNT(*) OVER (PARTITION BY proof.family, proof.event_id) = 1;

  UPDATE `${PROJECT_ID}.${DATASET_ID}.question_events` target
  SET turn_id = IF(proof.turn_receipt_verified AND NULLIF(target.turn_id, '') IS NULL,
                   COALESCE(NULLIF(proof.turn_id, ''), target.turn_id), target.turn_id),
    mode = IF(proof.mode IN ('internal', 'websearch', 'standard'), proof.mode, target.mode),
    is_followup = COALESCE(target.is_followup, proof.is_followup),
    receipt_failure = COALESCE(target.receipt_failure, proof.receipt_failure)
  FROM _accepted_attempt_evidence proof
  WHERE proof.family = 'question'
    AND target.question_date BETWEEN DATE_SUB(event_partition_start, INTERVAL 1 DAY)
      AND DATE_ADD(event_partition_end, INTERVAL 1 DAY)
    AND target.event_id = proof.event_id AND target.request_id = proof.request_id
    AND target.user_id = proof.user_id AND target.roster_id = proof.roster_id
    AND target.space_id IN ('lcs', 'misw')
    AND (target.space_id = proof.space_id OR (target.space_id = 'lcs' AND proof.space_id = 'unattributed' AND proof.turn_receipt_verified))
    AND target.conversation_id = proof.conversation_id
    AND (NULLIF(target.message_id, '') = proof.message_id OR
      (NULLIF(target.message_id, '') IS NULL AND NULLIF(target.turn_id, '') = proof.turn_id))
    AND (NULLIF(target.turn_id, '') IS NULL OR target.turn_id = proof.turn_id)
    AND (NULLIF(target.trace_id, '') IS NULL OR NULLIF(proof.trace_id, '') IS NULL OR target.trace_id = proof.trace_id)
    AND (COALESCE(target.mode, '') NOT IN ('internal', 'websearch', 'standard') OR
      COALESCE(proof.mode, '') NOT IN ('internal', 'websearch', 'standard') OR target.mode = proof.mode)
    AND ((proof.turn_receipt_verified AND NULLIF(proof.turn_id, '') IS NOT NULL AND NULLIF(target.turn_id, '') IS NULL)
      OR (COALESCE(target.mode, '') NOT IN ('internal', 'websearch', 'standard')
      AND proof.mode IN ('internal', 'websearch', 'standard')) OR (target.is_followup IS NULL AND proof.is_followup IS NOT NULL)
      OR (target.receipt_failure IS NULL AND proof.receipt_failure IN ('failed', 'cancelled')));

  UPDATE `${PROJECT_ID}.${DATASET_ID}.answer_events` target
  SET turn_id = IF(proof.turn_receipt_verified AND NULLIF(target.turn_id, '') IS NULL,
                   COALESCE(NULLIF(proof.turn_id, ''), target.turn_id), target.turn_id),
    mode = IF(proof.mode IN ('internal', 'websearch', 'standard'), proof.mode, target.mode)
  FROM _accepted_attempt_evidence proof
  WHERE proof.family = 'answer'
    AND target.answer_date BETWEEN DATE_SUB(event_partition_start, INTERVAL 1 DAY)
      AND DATE_ADD(event_partition_end, INTERVAL 1 DAY)
    AND target.event_id = proof.event_id AND target.request_id = proof.request_id
    AND target.user_id = proof.user_id AND target.roster_id = proof.roster_id
    AND target.space_id IN ('lcs', 'misw')
    AND (target.space_id = proof.space_id OR (target.space_id = 'lcs' AND proof.space_id = 'unattributed' AND proof.turn_receipt_verified))
    AND target.conversation_id = proof.conversation_id
    AND (NULLIF(target.message_id, '') = proof.message_id OR
      (NULLIF(target.message_id, '') IS NULL AND NULLIF(target.turn_id, '') = proof.turn_id))
    AND (NULLIF(target.turn_id, '') IS NULL OR target.turn_id = proof.turn_id)
    AND (NULLIF(target.trace_id, '') IS NULL OR NULLIF(proof.trace_id, '') IS NULL OR target.trace_id = proof.trace_id)
    AND (COALESCE(target.mode, '') NOT IN ('internal', 'websearch', 'standard') OR
      COALESCE(proof.mode, '') NOT IN ('internal', 'websearch', 'standard') OR target.mode = proof.mode)
    AND ((proof.turn_receipt_verified AND NULLIF(proof.turn_id, '') IS NOT NULL AND NULLIF(target.turn_id, '') IS NULL)
      OR (COALESCE(target.mode, '') NOT IN ('internal', 'websearch', 'standard')
      AND proof.mode IN ('internal', 'websearch', 'standard')));

END IF;
