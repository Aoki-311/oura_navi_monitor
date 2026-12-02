SET chat_replay_receipts = ARRAY(
  WITH counts AS (
    SELECT t.roster_id,
      COUNT(DISTINCT a.event_id) AS raw_count,
      COUNT(DISTINCT IF(NULLIF(a.turn_id, '') IS NOT NULL, a.event_id, NULL)) AS raw_turns,
      COUNT(DISTINCT IF(a.mode IN ('internal', 'websearch', 'standard'), a.event_id, NULL)) AS raw_modes,
      COUNT(DISTINCT IF(a.event_family = 'answer_completed', a.event_id, NULL)) AS raw_answers,
      COUNT(DISTINCT IF(a.event_family = 'answer_completed' AND SAFE_CAST(JSON_VALUE(a.payload_json, '$.total_latency_ms') AS INT64)>0,
                        a.event_id, NULL)) AS raw_durations,
      COUNT(DISTINCT IF(a.event_family = 'answer_completed' AND NULLIF(JSON_VALUE(a.payload_json, '$.terminal'), '') IS NOT NULL,
                        a.event_id, NULL)) AS raw_terminals,
      -- Runtime steps stay in the pipeline issue ledger. Their unsupported-family
      -- notice alone does not mean a person's question or answer is missing.
      COUNT(DISTINCT IF(i.disposition = 'row_quarantined'
        AND NOT (COALESCE(s.event_family, '') = 'runtime_operation'
                 AND COALESCE(i.issue_code, '') = 'unsupported_event_family'),
        s.source_event_hash, NULL)) AS quarantined_count,
      MIN(s.source_ts) AS first_observed
    FROM UNNEST(@replay_targets) t LEFT JOIN _run_monitor_source s
      ON s.user_id = t.user_id AND s.source_ts >= t.delivery_start AND s.source_ts < t.delivery_end
      AND s.replay_occurred_ts >= t.occurred_start AND s.replay_occurred_ts < t.occurred_end
    LEFT JOIN _run_admissible_monitor_events a USING (source_event_hash)
    LEFT JOIN _run_event_issues i USING (source_event_hash)
    GROUP BY t.roster_id
  ), final_targets AS (
    SELECT * FROM UNNEST(@replay_targets) WHERE final_counts
  ), confirmed_facts AS (
    SELECT t.roster_id, f.event_id, f.record_origin AS origin
    FROM `${PROJECT_ID}.${DATASET_ID}.question_events` f JOIN final_targets t USING (roster_id, user_id)
    WHERE f.question_date BETWEEN DATE(@replay_count_start, @replay_timezone) AND DATE(@replay_count_end, @replay_timezone)
      AND f.question_ts >= t.occurred_start AND f.question_ts < t.occurred_end
    UNION ALL
    SELECT t.roster_id, f.event_id, f.record_origin AS origin
    FROM `${PROJECT_ID}.${DATASET_ID}.answer_events` f JOIN final_targets t USING (roster_id, user_id)
    WHERE f.answer_date BETWEEN DATE(@replay_count_start, @replay_timezone) AND DATE(@replay_count_end, @replay_timezone)
      AND f.answer_ts >= t.occurred_start AND f.answer_ts < t.occurred_end
    UNION ALL
    SELECT t.roster_id, f.event_id, 'canonical_event' AS origin
    FROM `${PROJECT_ID}.${DATASET_ID}.answer_action_events` f JOIN final_targets t USING (roster_id, user_id)
    WHERE f.action_date BETWEEN DATE(@replay_count_start, @replay_timezone) AND DATE(@replay_count_end, @replay_timezone)
      AND f.action_ts >= t.occurred_start AND f.action_ts < t.occurred_end
  ), final_counts AS (
    SELECT t.roster_id, COUNT(DISTINCT IF(f.origin = 'canonical_event', f.event_id, NULL)) AS confirmed_canonical,
      COUNT(DISTINCT IF(f.origin = 'firestore_history', f.event_id, NULL)) AS confirmed_fallback
    FROM final_targets t LEFT JOIN confirmed_facts f USING (roster_id) GROUP BY t.roster_id
  ), rejected AS (
    SELECT f.roster_id, f.event_id FROM UNNEST(@replay_questions) f
    WHERE NOT EXISTS (SELECT 1 FROM _replay_questions a WHERE a.roster_id = f.roster_id AND a.event_id = f.event_id) AND NOT EXISTS (
      SELECT 1 FROM _history_attempt_decisions d WHERE d.resolved AND d.family = 'question'
        AND d.old_id = f.event_id AND d.user_id = f.user_id AND d.roster_id = f.roster_id
        AND d.conversation_id = f.conversation_id AND d.space_id = COALESCE(f.space_id, 'unattributed'))
    UNION ALL
    SELECT f.roster_id, f.event_id FROM UNNEST(@replay_answers) f
    WHERE NOT EXISTS (SELECT 1 FROM _replay_answers a WHERE a.roster_id = f.roster_id AND a.event_id = f.event_id) AND NOT EXISTS (
      SELECT 1 FROM _history_attempt_decisions d WHERE d.resolved AND d.family = 'answer'
        AND d.old_id = f.event_id AND d.user_id = f.user_id AND d.roster_id = f.roster_id
        AND d.conversation_id = f.conversation_id AND d.space_id = COALESCE(f.space_id, 'unattributed'))
    UNION ALL
    SELECT d.roster_id, d.old_id FROM _history_attempt_decisions d
    JOIN UNNEST(@replay_targets) t USING (roster_id, user_id)
    WHERE NOT d.resolved AND d.fact_date BETWEEN DATE(t.start_at, @replay_timezone) AND DATE(t.end_at, @replay_timezone)
  ), fallback AS (
    SELECT f.roster_id, f.event_id FROM _replay_questions f
    JOIN `${PROJECT_ID}.${DATASET_ID}.question_events` q USING (event_id, roster_id)
    WHERE q.question_date BETWEEN DATE(@analytics_start, @replay_timezone) AND DATE(@window_end, @replay_timezone)
      AND q.record_origin = 'firestore_history'
    UNION ALL
    SELECT f.roster_id, f.event_id FROM _replay_answers f
    JOIN `${PROJECT_ID}.${DATASET_ID}.answer_events` a USING (event_id, roster_id)
    WHERE a.answer_date BETWEEN DATE(@analytics_start, @replay_timezone) AND DATE(@window_end, @replay_timezone)
      AND a.record_origin = 'firestore_history'
  ), fallback_counts AS (
    SELECT roster_id, COUNT(DISTINCT event_id) AS n FROM fallback GROUP BY roster_id
  ), rejected_counts AS (
    SELECT roster_id, COUNT(DISTINCT event_id) AS n FROM rejected GROUP BY roster_id
  ), repair_issue_counts AS (
    SELECT roster_id, COUNT(DISTINCT event_id) AS n FROM _conversation_repair_issues GROUP BY roster_id
  )
  SELECT AS STRUCT counts.roster_id, counts.raw_count,
    COALESCE(fallback_counts.n, 0) AS fallback_count,
    counts.quarantined_count + COALESCE(rejected_counts.n, 0) + COALESCE(repair_issue_counts.n, 0) AS quarantined_count,
    counts.first_observed, replay_oldest_partition, replay_expiration_days,
    coverage.retained_micros, coverage.delivery_retained_micros, counts.raw_turns, counts.raw_modes, counts.raw_answers, counts.raw_durations, counts.raw_terminals,
    final.confirmed_canonical, final.confirmed_fallback
  FROM counts JOIN _person_replay_retention coverage USING (roster_id) LEFT JOIN final_counts final USING (roster_id)
  LEFT JOIN fallback_counts USING (roster_id)
  LEFT JOIN rejected_counts USING (roster_id)
  LEFT JOIN repair_issue_counts USING (roster_id)
);
