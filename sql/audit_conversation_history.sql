-- Read-only inventory before a repair. Supply retained first and last dates.
SELECT event_id, COUNT(*) AS copies, MIN(updated_date) AS earliest_partition,
       MAX(updated_date) AS latest_partition, COUNTIF(source_event_ts IS NULL) AS missing_source_time,
       COUNT(DISTINCT NULLIF(roster_id, '')) AS roster_owners,
       COUNT(DISTINCT NULLIF(user_id, '')) AS subjects,
       COUNT(DISTINCT IF(space_id = 'misw', 'misw', 'lcs-root')) AS source_roots
FROM `${PROJECT_ID}.${DATASET_ID}.conversation_events`
WHERE updated_date BETWEEN @audit_start_date AND @audit_end_date
GROUP BY event_id
HAVING copies > 1 OR missing_source_time > 0
ORDER BY copies DESC, event_id
