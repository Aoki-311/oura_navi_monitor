-- Cloud Logging owns the two raw destination tables. TO_JSON_STRING keeps this
-- view publishable before and after the stdout schema first gains jsonPayload:
-- no query references a field that may not exist in the current raw schema.
CREATE OR REPLACE VIEW `${PROJECT_ID}.${DATASET_ID}.monitor_event_source` AS
WITH reviewed_lcs_writers AS (
  ${REVIEWED_LCS_WRITERS}
), serialized AS (
  SELECT
    timestamp AS source_ts,
    TO_JSON_STRING(raw) AS raw_json
  FROM `${PROJECT_ID}.${DATASET_ID}.run_googleapis_com_stdout` raw
  WHERE timestamp IS NOT NULL
), normalized AS (
  SELECT
    source_ts,
    raw_json,
    COALESCE(
      SAFE.PARSE_JSON(JSON_QUERY(raw_json, '$.jsonPayload')),
      SAFE.PARSE_JSON(JSON_VALUE(raw_json, '$.textPayload'))
    ) AS event_payload
  FROM serialized
  WHERE JSON_VALUE(raw_json, '$.resource.labels.service_name') = '${SOURCE_SERVICE}'
    AND JSON_VALUE(raw_json, '$.resource.type') = 'cloud_run_revision'
    AND JSON_VALUE(raw_json, '$.resource.labels.project_id') = 'lcs-developer-483404'
    AND JSON_VALUE(raw_json, '$.resource.labels.location') = 'us-central1'
)
SELECT
  source_ts,
  JSON_VALUE(raw_json, '$.insertId') AS insert_id,
  JSON_VALUE(event_payload, '$.event_id') AS event_id,
  JSON_VALUE(event_payload, '$.event_family') AS event_family,
  JSON_VALUE(event_payload, '$.monitor_contract_version') AS monitor_contract_version,
  SAFE_CAST(JSON_VALUE(event_payload, '$.event_ts') AS TIMESTAMP) AS event_ts,
  COALESCE(
    NULLIF(JSON_VALUE(raw_json, '$.trace'), ''),
    NULLIF(JSON_VALUE(event_payload, '$."logging.googleapis.com/trace"'), '')
  ) AS cloud_trace,
  COALESCE(
    NULLIF(JSON_VALUE(raw_json, '$.spanId'), ''),
    NULLIF(JSON_VALUE(event_payload, '$."logging.googleapis.com/spanId"'), '')
  ) AS cloud_span_id,
  JSON_VALUE(event_payload, '$.trace_id') AS trace_id,
  JSON_VALUE(event_payload, '$.request_id') AS request_id,
  JSON_VALUE(event_payload, '$.conversation_id') AS conversation_id,
  JSON_VALUE(event_payload, '$.turn_id') AS turn_id,
  JSON_VALUE(event_payload, '$.message_id') AS message_id,
  JSON_VALUE(event_payload, '$.user_id') AS user_id,
  JSON_VALUE(event_payload, '$.mode') AS mode,
  CASE
    WHEN writer.revision IS NOT NULL AND
      (JSON_VALUE(event_payload, '$.space_id') = 'misw' OR JSON_VALUE(event_payload, '$.spaceId') = 'misw')
      THEN 'invalid'
    WHEN JSON_QUERY(event_payload, '$.space_id') IS NOT NULL
      AND JSON_QUERY(event_payload, '$.spaceId') IS NOT NULL
      AND JSON_VALUE(event_payload, '$.space_id') IS DISTINCT FROM JSON_VALUE(event_payload, '$.spaceId')
      THEN 'invalid'
    WHEN JSON_QUERY(event_payload, '$.space_id') IS NOT NULL
      THEN COALESCE(JSON_VALUE(event_payload, '$.space_id'), 'invalid')
    WHEN JSON_QUERY(event_payload, '$.spaceId') IS NOT NULL
      THEN COALESCE(JSON_VALUE(event_payload, '$.spaceId'), 'invalid')
  END AS space_id,
  -- Cloud Run resource labels identify the immutable writer independently of the payload.
  COALESCE(
    source_ts >= writer.valid_from
    AND SAFE_CAST(JSON_VALUE(event_payload, '$.event_ts') AS TIMESTAMP) >= writer.valid_from
    AND (NULLIF(JSON_VALUE(event_payload, '$.revision_name'), '') IS NULL
         OR JSON_VALUE(event_payload, '$.revision_name') = writer.revision)
    AND (NULLIF(JSON_VALUE(event_payload, '$.git_sha'), '') IS NULL
         OR JSON_VALUE(event_payload, '$.git_sha') IN (writer.git_sha, SUBSTR(writer.git_sha, 1, 7))),
    FALSE) AS legacy_lcs_proven,
  JSON_VALUE(event_payload, '$.device_class') AS device_class,
  JSON_VALUE(event_payload, '$.endpoint_class') AS endpoint_class,
  JSON_VALUE(event_payload, '$.revision_name') AS revision_name,
  JSON_VALUE(event_payload, '$.git_sha') AS git_sha,
  JSON_VALUE(event_payload, '$.build_id') AS build_id,
  JSON_VALUE(event_payload, '$.payload_json') AS payload_json
FROM normalized
LEFT JOIN reviewed_lcs_writers writer
  ON JSON_VALUE(raw_json, '$.resource.labels.revision_name') = writer.revision
WHERE JSON_VALUE(event_payload, '$.monitor_event') = 'true'
  -- News/Society owns its source and validation. All other families, including
  -- missing or unknown ones, remain visible to the Chat pipeline's validator.
  AND COALESCE(JSON_VALUE(event_payload, '$.event_family'), '') != 'news_usage';

CREATE OR REPLACE VIEW `${PROJECT_ID}.${DATASET_ID}.http_request_source` AS
WITH serialized AS (
  SELECT timestamp AS source_ts, TO_JSON_STRING(raw) AS raw_json
  FROM `${PROJECT_ID}.${DATASET_ID}.run_googleapis_com_requests` raw
  WHERE timestamp IS NOT NULL
), normalized AS (
  SELECT
    source_ts,
    raw_json,
    REGEXP_EXTRACT(
      JSON_VALUE(raw_json, '$.httpRequest.requestUrl'),
      r'^https?://[^/]+([^?]*)'
    ) AS request_path
  FROM serialized
), classified AS (
  SELECT
    *,
    CASE
      WHEN REGEXP_CONTAINS(
        request_path,
        r'^/v[0-9]+/debug/ask(/enhance_full)?/stream/?$'
      ) THEN 'debug_ask_stream'
      WHEN REGEXP_CONTAINS(
        request_path,
        r'^/v[0-9]+/debug/ask(/enhance_full)?/?$'
      ) THEN 'debug_ask'
      WHEN REGEXP_CONTAINS(
        request_path,
        r'^/v[0-9]+/ask(/enhance_full)?/stream/?$'
      ) THEN 'ask_stream'
      WHEN REGEXP_CONTAINS(
        request_path,
        r'^/v[0-9]+/ask(/enhance_full)?/?$'
      ) THEN 'ask'
      WHEN REGEXP_CONTAINS(
        request_path,
        r'^/v[0-9]+/conversations/[^/]+/messages/[^/]+/?$'
      ) THEN 'message_write'
      WHEN REGEXP_CONTAINS(request_path, r'^/v[0-9]+/conversations')
        THEN 'conversation'
      ELSE 'other'
    END AS endpoint_class
  FROM normalized
)
SELECT
  source_ts,
  JSON_VALUE(raw_json, '$.insertId') AS insert_id,
  JSON_VALUE(raw_json, '$.httpRequest.requestMethod') AS method,
  JSON_VALUE(raw_json, '$.httpRequest.requestUrl') AS request_url,
  request_path,
  endpoint_class,
  endpoint_class IN ('ask', 'ask_stream') AS business_ask,
  SAFE_CAST(JSON_VALUE(raw_json, '$.httpRequest.status') AS INT64) AS status,
  JSON_VALUE(raw_json, '$.httpRequest.latency') AS latency_text,
  NULLIF(JSON_VALUE(raw_json, '$.trace'), '') AS cloud_trace,
  NULLIF(JSON_VALUE(raw_json, '$.spanId'), '') AS cloud_span_id,
  JSON_VALUE(raw_json, '$.resource.labels.revision_name') AS revision_name
FROM classified
WHERE JSON_VALUE(raw_json, '$.resource.labels.service_name') = '${SOURCE_SERVICE}';

-- The legacy refresh wrote the accepted event identity but did not persist BU.
-- Prune partitions predating the first reviewed writer; later deliveries remain eligible.
-- Keep rejected variants in the window count: a valid copy cannot hide a conflict.
CREATE OR REPLACE VIEW `${PROJECT_ID}.${DATASET_ID}.monitor_legacy_event_identity` AS
WITH variants AS (
  SELECT DISTINCT event_family, event_id, source_ts, event_ts, user_id, request_id,
    conversation_id, turn_id, space_id, legacy_lcs_proven, trace_id, mode,
    endpoint_class IN ('ask', 'ask_stream') AND
      COALESCE(SAFE_CAST(JSON_VALUE(payload_json, '$.valid_question') AS BOOL), FALSE) AS valid_business_question
  FROM `${PROJECT_ID}.${DATASET_ID}.monitor_event_source`
  WHERE source_ts >= TIMESTAMP('${REVIEWED_LCS_FIRST}')
    AND event_family IN ('question_received', 'answer_completed')
    AND NULLIF(event_id, '') IS NOT NULL
), unique_records AS (
  SELECT *
  FROM variants
  QUALIFY COUNT(*) OVER (PARTITION BY event_family, event_id) = 1
)
SELECT event_family, event_id, source_ts, event_ts, user_id, request_id, conversation_id, turn_id,
  'lcs' AS space_id, trace_id, mode, valid_business_question
FROM unique_records
WHERE legacy_lcs_proven AND (space_id IS NULL OR space_id = 'lcs')
  AND NULLIF(user_id, '') IS NOT NULL AND NULLIF(request_id, '') IS NOT NULL
  AND NULLIF(conversation_id, '') IS NOT NULL AND NULLIF(turn_id, '') IS NOT NULL;
