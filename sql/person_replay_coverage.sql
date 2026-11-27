DECLARE replay_retained_days ARRAY<DATE> DEFAULT [];
DECLARE replay_oldest_partition TIMESTAMP;
DECLARE replay_expiration_days FLOAT64;
IF EXISTS (SELECT 1 FROM UNNEST(@replay_targets)) THEN
  -- These describe the actual exported stdout table. Empty or unpartitioned
  -- metadata is unknown coverage, never evidence that a person did not use it.
  BEGIN
    SET replay_retained_days = ARRAY(
      SELECT DISTINCT SAFE.PARSE_DATE('%Y%m%d', SUBSTR(partition_id, 1, 8)) AS day
      FROM `${PROJECT_ID}.${DATASET_ID}.INFORMATION_SCHEMA.PARTITIONS`
      WHERE table_name = 'run_googleapis_com_stdout' AND total_rows > 0
        AND SAFE.PARSE_DATE('%Y%m%d', SUBSTR(partition_id, 1, 8)) IS NOT NULL ORDER BY day
    );
    SET replay_oldest_partition = TIMESTAMP(replay_retained_days[SAFE_OFFSET(0)]);
    SET replay_expiration_days = (
      SELECT MAX(SAFE_CAST(option_value AS FLOAT64))
      FROM `${PROJECT_ID}.${DATASET_ID}.INFORMATION_SCHEMA.TABLE_OPTIONS`
      WHERE table_name = 'run_googleapis_com_stdout' AND option_name = 'partition_expiration_days'
    );
  EXCEPTION WHEN ERROR THEN
    -- Retention is diagnostic. If the runtime cannot inspect table metadata,
    -- keep publishing available facts and label the history coverage unknown.
    SET replay_retained_days = [];
    SET replay_oldest_partition = NULL;
    SET replay_expiration_days = NULL;
  END;
END IF;

-- A missing middle partition cannot certify zero activity for the interval.
CREATE TEMP TABLE _person_replay_retention AS
SELECT t.roster_id, IFNULL((
    SELECT SUM(GREATEST(0, TIMESTAMP_DIFF(LEAST(t.end_at, TIMESTAMP_ADD(TIMESTAMP(day), INTERVAL 1 DAY)),
      GREATEST(t.start_at, TIMESTAMP(day)), MICROSECOND)))
    FROM UNNEST(replay_retained_days) day
    WHERE day BETWEEN DATE(t.start_at) AND DATE(t.end_at)
  ), 0) AS retained_micros, IFNULL((
    SELECT SUM(GREATEST(0, TIMESTAMP_DIFF(LEAST(t.delivery_end, TIMESTAMP_ADD(TIMESTAMP(day), INTERVAL 1 DAY)),
      GREATEST(t.delivery_start, TIMESTAMP(day)), MICROSECOND)))
    FROM UNNEST(replay_retained_days) day
    WHERE day BETWEEN DATE(t.delivery_start) AND DATE(t.delivery_end)
  ), 0) AS delivery_retained_micros
FROM UNNEST(@replay_targets) t;
