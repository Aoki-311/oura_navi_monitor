-- Required parameters: @user_scope_rows, @conversation_rows, @citation_rows,
-- @conversation_partition_start, @conversation_partition_end,
-- @citation_partition_start, @citation_partition_end.

-- Run-versioned double buffer: retrying the same run replaces only its own
-- unpublished rows. The last published run remains queryable while this
-- transaction builds and validates the candidate, and is retained after the
-- pointer flips so an API request that already captured the old receipt can
-- finish against that exact roster.
DELETE FROM `${PROJECT_ID}.${DATASET_ID}.user_scope`
WHERE snapshot_run_id = @run_id;

INSERT INTO `${PROJECT_ID}.${DATASET_ID}.user_scope` (
  snapshot_run_id, snapshot_scope_policy_version, snapshot_created_at,
  roster_id, user_id, name, email, email_verified_since, area, area_key, workplace, role, department,
  mr_experience, hire_year, team, label_ids_json, labels_json,
  is_active, global_scope_enabled, user_map_scope_enabled,
  is_admin, updated_at, roster_isolated_count, roster_issue_counts_json, roster_export_scope_json,
  roster_diagnostic_fingerprint, global_label_catalog_status,
  global_label_catalog_issues_json, user_map_label_catalog_status,
  user_map_label_catalog_issues_json
)
SELECT
  snapshot_run_id, @scope_policy_version, snapshot_created_at,
  roster_id, user_id, name, email, email_verified_since, area, area_key, workplace, role, department,
  mr_experience, hire_year, team, label_ids_json, labels_json,
  is_active, global_scope_enabled, user_map_scope_enabled,
  is_admin, updated_at, roster_isolated_count, roster_issue_counts_json, roster_export_scope_json,
  roster_diagnostic_fingerprint, global_label_catalog_status,
  global_label_catalog_issues_json, user_map_label_catalog_status,
  user_map_label_catalog_issues_json
FROM UNNEST(@user_scope_rows);

-- Existing single-buffer rows receive NULL in the additive migration. Remove
-- them only inside this publish transaction, after the complete run-versioned
-- candidate exists. A failed quality gate rolls this deletion back together
-- with the candidate, so the old production projection never disappears in
-- an intermediate state.
DELETE FROM `${PROJECT_ID}.${DATASET_ID}.user_scope`
WHERE snapshot_run_id IS NULL;

DELETE FROM `${PROJECT_ID}.${DATASET_ID}.user_scope`
WHERE snapshot_created_at < TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 7 DAY)
  AND snapshot_run_id != @run_id
  AND snapshot_run_id != COALESCE((
    SELECT published_run_id
    FROM `${PROJECT_ID}.${DATASET_ID}.pipeline_state`
    WHERE source = 'published'
    LIMIT 1
  ), '')
  -- The additive News publisher may remain on an older successful roster
  -- while its own source is unavailable.  Protect that exact snapshot without
  -- directly referencing an additive column before its schema migration.
  AND snapshot_run_id != COALESCE((
    SELECT JSON_VALUE(
      TO_JSON_STRING(state), '$.roster_snapshot_run_id'
    )
    FROM `${PROJECT_ID}.${DATASET_ID}.pipeline_state` state
    WHERE source = 'news_usage' AND status = 'succeeded'
    LIMIT 1
  ), '');

-- updated_date can move. Locate the partitions by stable key before touching
-- facts. The key-only lookup is skipped for empty projections. Both read and
-- replacement execute inside the publisher transaction and its shared lease.
CREATE TEMP TABLE _conversation_repair_issues (event_id STRING, roster_id STRING);
IF ARRAY_LENGTH(@conversation_rows) > 0 THEN
  BEGIN
    DECLARE previous_days ARRAY<DATE> DEFAULT ARRAY(
      SELECT DISTINCT updated_date FROM `${PROJECT_ID}.${DATASET_ID}.conversation_events`
      WHERE updated_date BETWEEN DATE '0001-01-01' AND DATE '9999-12-31'
        AND event_id IN (SELECT row.event_id FROM UNNEST(@conversation_rows) row)
    );
    CREATE TEMP TABLE conversation_candidates AS
    SELECT space_id, event_id, conversation_id, user_id, roster_id, first_active_at, last_active_at,
      updated_date, user_message_count, assistant_message_count, followup_count, active_days, primary_mode,
      status, source_event_ts, materialized_at, FALSE AS incoming
    FROM `${PROJECT_ID}.${DATASET_ID}.conversation_events`
    WHERE updated_date IN UNNEST(previous_days)
      AND event_id IN (SELECT row.event_id FROM UNNEST(@conversation_rows) row)
    UNION ALL
    SELECT space_id, event_id, conversation_id, user_id, roster_id, first_active_at, last_active_at,
      updated_date, user_message_count, assistant_message_count, followup_count, active_days, primary_mode,
      status, source_event_ts, materialized_at, TRUE AS incoming
    FROM UNNEST(@conversation_rows);

    -- At an equal source time a fresh verified projection supersedes a stored
    -- snapshot. Conflicting equally recent snapshots without this tie-breaker
    -- need investigation before an old copy can safely be removed.
    CREATE TEMP TABLE latest_conversations AS
    SELECT * FROM (
      SELECT *, DENSE_RANK() OVER (
        PARTITION BY event_id ORDER BY source_event_ts DESC, incoming DESC
      ) AS snapshot_rank FROM conversation_candidates
    ) WHERE snapshot_rank = 1;
    INSERT INTO _conversation_repair_issues (event_id, roster_id)
    SELECT DISTINCT incoming.event_id, incoming.roster_id FROM UNNEST(@conversation_rows) incoming
    JOIN (
      SELECT event_id FROM conversation_candidates
      GROUP BY event_id
      HAVING COUNT(DISTINCT NULLIF(user_id, '')) > 1 OR COUNT(DISTINCT NULLIF(roster_id, '')) > 1
        OR COUNT(DISTINCT NULLIF(conversation_id, '')) > 1
        OR COUNT(DISTINCT IF(space_id = 'misw', 'misw', 'lcs-root')) > 1
        OR COUNTIF(source_event_ts IS NULL OR updated_date IS NULL
            OR NULLIF(user_id, '') IS NULL OR NULLIF(roster_id, '') IS NULL OR NULLIF(conversation_id, '') IS NULL) > 0
      UNION DISTINCT
      SELECT event_id FROM latest_conversations c GROUP BY event_id
      HAVING COUNT(DISTINCT TO_JSON_STRING(STRUCT(
        c.first_active_at, c.last_active_at, c.updated_date, c.user_message_count, c.assistant_message_count,
        c.followup_count, c.active_days, c.primary_mode, c.status
      ))) > 1
    ) ambiguous USING (event_id);
    DELETE FROM latest_conversations WHERE event_id IN (SELECT event_id FROM _conversation_repair_issues);

    DELETE FROM `${PROJECT_ID}.${DATASET_ID}.conversation_events`
    WHERE updated_date IN UNNEST(previous_days)
      AND event_id IN (SELECT event_id FROM latest_conversations);
    INSERT INTO `${PROJECT_ID}.${DATASET_ID}.conversation_events` (space_id, event_id, conversation_id,
      user_id, roster_id, first_active_at, last_active_at, updated_date, user_message_count,
      assistant_message_count, followup_count, active_days, primary_mode, status, source_event_ts,
      materialized_at)
    WITH chosen AS (
      SELECT *, ROW_NUMBER() OVER (PARTITION BY event_id ORDER BY materialized_at DESC) AS copy_number
      FROM latest_conversations
    )
    SELECT IF(candidate.space_id = 'misw', 'misw', COALESCE(known.space_id, 'unattributed')),
      candidate.event_id, candidate.conversation_id, candidate.user_id, candidate.roster_id,
      candidate.first_active_at, candidate.last_active_at, candidate.updated_date,
      candidate.user_message_count, candidate.assistant_message_count, candidate.followup_count,
      candidate.active_days, candidate.primary_mode, candidate.status, candidate.source_event_ts,
      candidate.materialized_at
    FROM chosen candidate
    JOIN (
      SELECT event_id, MAX(IF(space_id = 'lcs', 'lcs', NULL)) AS space_id
      FROM conversation_candidates GROUP BY event_id
    ) known USING (event_id)
    WHERE candidate.copy_number = 1;
  END;
END IF;

MERGE `${PROJECT_ID}.${DATASET_ID}.citation_events` target
USING (SELECT * FROM UNNEST(@citation_rows)) source
ON target.event_id = source.event_id
AND target.answer_date BETWEEN @citation_partition_start AND @citation_partition_end
WHEN MATCHED AND (
  (NULLIF(target.user_id, '') IS NOT NULL AND NULLIF(source.user_id, '') IS NOT NULL AND target.user_id != source.user_id)
  OR (NULLIF(target.roster_id, '') IS NOT NULL AND NULLIF(source.roster_id, '') IS NOT NULL AND target.roster_id != source.roster_id)
  OR (NULLIF(target.message_id, '') IS NOT NULL AND NULLIF(source.message_id, '') IS NOT NULL AND target.message_id != source.message_id)
  OR (COALESCE(target.space_id, '') = 'misw') != (COALESCE(source.space_id, '') = 'misw')
) THEN UPDATE SET event_id = ERROR('existing fact contradicts source identity')
WHEN MATCHED THEN UPDATE SET
  space_id = IF((COALESCE(target.space_id, '') = 'misw') = (COALESCE(source.space_id, '') = 'misw'),
    COALESCE(NULLIF(source.space_id, 'unattributed'), target.space_id, 'unattributed'), ERROR('history business space conflict')),
  answer_event_id = source.answer_event_id,
  answer_ts = source.answer_ts,
  answer_date = source.answer_date,
  user_id = source.user_id,
  roster_id = source.roster_id,
  message_id = source.message_id,
  citation_order = source.citation_order,
  source_type = source.source_type,
  source_system = source.source_system,
  document_key = source.document_key,
  display_title = source.display_title,
  page_number = source.page_number,
  access_status = source.access_status,
  trust_tier = source.trust_tier,
  primary_product_key = source.primary_product_key,
  source_event_ts = source.source_event_ts,
  materialized_at = source.materialized_at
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
