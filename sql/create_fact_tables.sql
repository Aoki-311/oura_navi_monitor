CREATE TABLE IF NOT EXISTS `${PROJECT_ID}.${DATASET_ID}.http_request_events` (
  event_id STRING NOT NULL,
  request_ts TIMESTAMP NOT NULL,
  request_date DATE NOT NULL,
  endpoint_class STRING,
  method STRING,
  status INT64,
  latency_ms INT64,
  revision_name STRING,
  source_event_ts TIMESTAMP,
  materialized_at TIMESTAMP
)
PARTITION BY request_date
CLUSTER BY endpoint_class, status, revision_name
OPTIONS (require_partition_filter = TRUE);
ALTER TABLE `${PROJECT_ID}.${DATASET_ID}.http_request_events`
SET OPTIONS (partition_expiration_days = NULL);

CREATE TABLE IF NOT EXISTS `${PROJECT_ID}.${DATASET_ID}.question_events` (
  event_id STRING NOT NULL,
  question_ts TIMESTAMP NOT NULL,
  question_date DATE NOT NULL,
  user_id STRING NOT NULL,
  roster_id STRING,
  request_id STRING,
  trace_id STRING,
  conversation_id STRING,
  turn_id STRING,
  is_followup BOOL,
  receipt_failure STRING,
  message_id STRING,
  mode STRING,
  device_class STRING,
  endpoint_class STRING,
  valid_question BOOL,
  attachment_count INT64,
  primary_question_category STRING,
  question_categories ARRAY<STRING>,
  classification_status STRING,
  analytics_contract_version STRING,
  classification_reason_codes ARRAY<STRING>,
  is_multi_intent BOOL,
  analytics_tasks ARRAY<STRING>,
  primary_product_key STRING,
  primary_product_name STRING,
  product_keys ARRAY<STRING>,
  product_names ARRAY<STRING>,
  product_candidate_count INT64,
  product_resolved_count INT64,
  product_resolution_status STRING,
  product_resolution_reason_codes ARRAY<STRING>,
  producer_revision STRING,
  producer_git_sha STRING,
  record_origin STRING,
  measurement_profile STRING,
  source_event_ts TIMESTAMP,
  materialized_at TIMESTAMP
)
PARTITION BY question_date
CLUSTER BY roster_id, primary_question_category, primary_product_key, mode
OPTIONS (require_partition_filter = TRUE);
ALTER TABLE `${PROJECT_ID}.${DATASET_ID}.question_events`
ADD COLUMN IF NOT EXISTS history_identity_pending BOOL,
ADD COLUMN IF NOT EXISTS is_followup BOOL,
ADD COLUMN IF NOT EXISTS receipt_failure STRING,
ADD COLUMN IF NOT EXISTS record_origin STRING,
ADD COLUMN IF NOT EXISTS measurement_profile STRING,
ADD COLUMN IF NOT EXISTS analytics_contract_version STRING,
ADD COLUMN IF NOT EXISTS classification_reason_codes ARRAY<STRING>,
ADD COLUMN IF NOT EXISTS product_resolution_status STRING,
ADD COLUMN IF NOT EXISTS product_resolution_reason_codes ARRAY<STRING>;
ALTER TABLE `${PROJECT_ID}.${DATASET_ID}.question_events`
SET OPTIONS (partition_expiration_days = NULL);

CREATE TABLE IF NOT EXISTS `${PROJECT_ID}.${DATASET_ID}.answer_events` (
  event_id STRING NOT NULL,
  answer_ts TIMESTAMP NOT NULL,
  answer_date DATE NOT NULL,
  user_id STRING NOT NULL,
  roster_id STRING,
  request_id STRING,
  trace_id STRING,
  conversation_id STRING,
  turn_id STRING,
  message_id STRING,
  mode STRING,
  device_class STRING,
  terminal STRING,
  runtime_status STRING,
  failure_stage STRING,
  failure_code STRING,
  primary_question_category STRING,
  question_categories ARRAY<STRING>,
  classification_status STRING,
  analytics_contract_version STRING,
  classification_reason_codes ARRAY<STRING>,
  is_multi_intent BOOL,
  analytics_tasks ARRAY<STRING>,
  primary_product_key STRING,
  primary_product_name STRING,
  product_keys ARRAY<STRING>,
  product_names ARRAY<STRING>,
  product_candidate_count INT64,
  product_resolved_count INT64,
  product_resolution_status STRING,
  product_resolution_reason_codes ARRAY<STRING>,
  demand_total INT64,
  delivered_demand_count INT64,
  partial_demand_count INT64,
  omitted_demand_count INT64,
  system_fault_count INT64,
  citation_count INT64,
  supported_claim_count INT64,
  unsupported_claim_count INT64,
  total_latency_ms INT64,
  latency_evidence STRING,
  persistence_evidence STRING,
  stage_latency_ms JSON,
  writer_error_code STRING,
  retry_count INT64,
  message_persisted BOOL,
  assistant_error_present BOOL,
  persistence_error_code STRING,
  measurement_available BOOL,
  complete_delivery BOOL,
  primary_failure_reason STRING,
  revision_name STRING,
  git_sha STRING,
  build_id STRING,
  record_origin STRING,
  measurement_profile STRING,
  source_event_ts TIMESTAMP,
  materialized_at TIMESTAMP
)
PARTITION BY answer_date
CLUSTER BY roster_id, terminal, primary_question_category, revision_name
OPTIONS (require_partition_filter = TRUE);
ALTER TABLE `${PROJECT_ID}.${DATASET_ID}.answer_events`
ADD COLUMN IF NOT EXISTS history_identity_pending BOOL,
ADD COLUMN IF NOT EXISTS latency_evidence STRING,
ADD COLUMN IF NOT EXISTS persistence_evidence STRING,
ADD COLUMN IF NOT EXISTS record_origin STRING,
ADD COLUMN IF NOT EXISTS measurement_profile STRING,
ADD COLUMN IF NOT EXISTS analytics_contract_version STRING,
ADD COLUMN IF NOT EXISTS classification_reason_codes ARRAY<STRING>,
ADD COLUMN IF NOT EXISTS product_resolution_status STRING,
ADD COLUMN IF NOT EXISTS product_resolution_reason_codes ARRAY<STRING>;
ALTER TABLE `${PROJECT_ID}.${DATASET_ID}.answer_events`
SET OPTIONS (partition_expiration_days = NULL);

CREATE TABLE IF NOT EXISTS `${PROJECT_ID}.${DATASET_ID}.answer_action_events` (
  space_id STRING,
  event_id STRING NOT NULL,
  action_ts TIMESTAMP NOT NULL,
  action_date DATE NOT NULL,
  user_id STRING NOT NULL,
  roster_id STRING,
  request_id STRING,
  conversation_id STRING,
  turn_id STRING,
  message_id STRING,
  target_message_id STRING,
  action STRING,
  feedback STRING,
  mode STRING,
  request_mode STRING,
  client_origin STRING,
  source_event_ts TIMESTAMP,
  materialized_at TIMESTAMP
)
PARTITION BY action_date
CLUSTER BY roster_id, action, target_message_id
OPTIONS (require_partition_filter = TRUE);
ALTER TABLE `${PROJECT_ID}.${DATASET_ID}.answer_action_events`
SET OPTIONS (partition_expiration_days = NULL);

CREATE TABLE IF NOT EXISTS `${PROJECT_ID}.${DATASET_ID}.demand_events` (
  space_id STRING,
  event_id STRING NOT NULL,
  question_event_id STRING NOT NULL,
  question_ts TIMESTAMP NOT NULL,
  question_date DATE NOT NULL,
  user_id STRING NOT NULL,
  roster_id STRING,
  demand_id STRING,
  demand_order INT64,
  question_category STRING,
  analytics_task STRING,
  analytics_contract_version STRING,
  classification_reason_codes ARRAY<STRING>,
  product_keys ARRAY<STRING>,
  product_names ARRAY<STRING>,
  product_resolution_status STRING,
  product_resolution_reason_codes ARRAY<STRING>,
  requirement STRING,
  delivery_state STRING,
  evidence_state STRING,
  system_fault STRING,
  reason_codes ARRAY<STRING>,
  source_event_ts TIMESTAMP,
  materialized_at TIMESTAMP
)
PARTITION BY question_date
CLUSTER BY question_category, delivery_state, roster_id
OPTIONS (require_partition_filter = TRUE);
ALTER TABLE `${PROJECT_ID}.${DATASET_ID}.demand_events`
ADD COLUMN IF NOT EXISTS analytics_contract_version STRING,
ADD COLUMN IF NOT EXISTS classification_reason_codes ARRAY<STRING>,
ADD COLUMN IF NOT EXISTS product_resolution_status STRING,
ADD COLUMN IF NOT EXISTS product_resolution_reason_codes ARRAY<STRING>;
ALTER TABLE `${PROJECT_ID}.${DATASET_ID}.demand_events`
SET OPTIONS (partition_expiration_days = NULL);

CREATE TABLE IF NOT EXISTS `${PROJECT_ID}.${DATASET_ID}.citation_events` (
  event_id STRING NOT NULL,
  answer_event_id STRING NOT NULL,
  answer_ts TIMESTAMP NOT NULL,
  answer_date DATE NOT NULL,
  user_id STRING NOT NULL,
  roster_id STRING,
  message_id STRING,
  citation_order INT64,
  source_type STRING,
  source_system STRING,
  document_key STRING,
  display_title STRING,
  page_number INT64,
  access_status STRING,
  trust_tier STRING,
  primary_product_key STRING,
  source_event_ts TIMESTAMP,
  materialized_at TIMESTAMP
)
PARTITION BY answer_date
CLUSTER BY source_type, primary_product_key, document_key
OPTIONS (require_partition_filter = TRUE);
ALTER TABLE `${PROJECT_ID}.${DATASET_ID}.citation_events`
SET OPTIONS (partition_expiration_days = NULL);

CREATE TABLE IF NOT EXISTS `${PROJECT_ID}.${DATASET_ID}.conversation_events` (
  event_id STRING NOT NULL,
  conversation_id STRING NOT NULL,
  user_id STRING NOT NULL,
  roster_id STRING,
  first_active_at TIMESTAMP,
  last_active_at TIMESTAMP,
  updated_date DATE NOT NULL,
  user_message_count INT64,
  assistant_message_count INT64,
  followup_count INT64,
  active_days INT64,
  primary_mode STRING,
  status STRING,
  source_event_ts TIMESTAMP,
  materialized_at TIMESTAMP
)
PARTITION BY updated_date
CLUSTER BY roster_id, primary_mode, status
OPTIONS (require_partition_filter = TRUE);
ALTER TABLE `${PROJECT_ID}.${DATASET_ID}.conversation_events`
SET OPTIONS (partition_expiration_days = NULL);

CREATE TABLE IF NOT EXISTS `${PROJECT_ID}.${DATASET_ID}.user_scope` (
  snapshot_run_id STRING NOT NULL,
  snapshot_scope_policy_version STRING,
  snapshot_created_at TIMESTAMP NOT NULL,
  roster_id STRING NOT NULL,
  user_id STRING,
  name STRING,
  email STRING,
  email_verified_since TIMESTAMP,
  area STRING,
  area_key STRING,
  workplace STRING,
  role STRING,
  department STRING,
  mr_experience STRING,
  hire_year INT64,
  team STRING,
  label_ids_json STRING,
  labels_json STRING,
  is_active BOOL,
  global_scope_enabled BOOL,
  user_map_scope_enabled BOOL,
  is_admin BOOL,
  updated_at TIMESTAMP NOT NULL,
  roster_isolated_count INT64,
  roster_issue_counts_json STRING,
  roster_export_scope_json STRING,
  roster_diagnostic_fingerprint STRING,
  global_label_catalog_status STRING,
  global_label_catalog_issues_json STRING,
  user_map_label_catalog_status STRING,
  user_map_label_catalog_issues_json STRING
)
CLUSTER BY snapshot_run_id, roster_id, area_key, department;
ALTER TABLE `${PROJECT_ID}.${DATASET_ID}.user_scope`
ADD COLUMN IF NOT EXISTS hire_year INT64,
ADD COLUMN IF NOT EXISTS team STRING,
ADD COLUMN IF NOT EXISTS snapshot_scope_policy_version STRING,
ADD COLUMN IF NOT EXISTS snapshot_run_id STRING,
ADD COLUMN IF NOT EXISTS snapshot_created_at TIMESTAMP,
ADD COLUMN IF NOT EXISTS name STRING,
ADD COLUMN IF NOT EXISTS email STRING,
ADD COLUMN IF NOT EXISTS email_verified_since TIMESTAMP,
ADD COLUMN IF NOT EXISTS label_ids_json STRING,
ADD COLUMN IF NOT EXISTS labels_json STRING,
ADD COLUMN IF NOT EXISTS roster_isolated_count INT64,
ADD COLUMN IF NOT EXISTS roster_issue_counts_json STRING,
ADD COLUMN IF NOT EXISTS roster_export_scope_json STRING,
ADD COLUMN IF NOT EXISTS roster_diagnostic_fingerprint STRING,
ADD COLUMN IF NOT EXISTS global_label_catalog_status STRING,
ADD COLUMN IF NOT EXISTS global_label_catalog_issues_json STRING,
ADD COLUMN IF NOT EXISTS user_map_label_catalog_status STRING,
ADD COLUMN IF NOT EXISTS user_map_label_catalog_issues_json STRING;

-- Privacy-safe, row-level disposition ledger. It stores only hashes and
-- closed operational codes: never raw event ids, user ids, payloads or text.
CREATE TABLE IF NOT EXISTS `${PROJECT_ID}.${DATASET_ID}.pipeline_event_issues` (
  source_event_hash STRING NOT NULL,
  issue_code STRING NOT NULL,
  disposition STRING NOT NULL,
  event_family STRING,
  source_ts TIMESTAMP NOT NULL,
  event_ts TIMESTAMP,
  first_run_id STRING NOT NULL,
  last_run_id STRING NOT NULL,
  first_observed_at TIMESTAMP NOT NULL,
  last_observed_at TIMESTAMP NOT NULL,
  observation_count INT64 NOT NULL,
  resolution_status STRING NOT NULL,
  resolved_at TIMESTAMP
)
CLUSTER BY resolution_status, disposition, issue_code, event_family;

-- Immutable per-run accounting without raw identifiers. This is the bridge
-- between a frozen source snapshot, its row disposition and the canonical
-- fact that a controlled backfill must prove was materialized.
CREATE TABLE IF NOT EXISTS `${PROJECT_ID}.${DATASET_ID}.pipeline_run_event_manifest` (
  run_id STRING NOT NULL,
  source_event_hash STRING NOT NULL,
  event_key_hash STRING,
  event_family STRING NOT NULL,
  source_ts TIMESTAMP NOT NULL,
  event_ts TIMESTAMP,
  disposition STRING NOT NULL,
  observed_at TIMESTAMP NOT NULL
)
PARTITION BY DATE(observed_at)
CLUSTER BY run_id, disposition, event_family
OPTIONS (require_partition_filter = TRUE);

ALTER TABLE `${PROJECT_ID}.${DATASET_ID}.question_events` ADD COLUMN IF NOT EXISTS space_id STRING;

ALTER TABLE `${PROJECT_ID}.${DATASET_ID}.answer_events` ADD COLUMN IF NOT EXISTS space_id STRING;

ALTER TABLE `${PROJECT_ID}.${DATASET_ID}.conversation_events` ADD COLUMN IF NOT EXISTS space_id STRING;

ALTER TABLE `${PROJECT_ID}.${DATASET_ID}.citation_events` ADD COLUMN IF NOT EXISTS space_id STRING;

ALTER TABLE `${PROJECT_ID}.${DATASET_ID}.question_events` ADD COLUMN IF NOT EXISTS user_message_id STRING;

ALTER TABLE `${PROJECT_ID}.${DATASET_ID}.answer_action_events` ADD COLUMN IF NOT EXISTS space_id STRING;

ALTER TABLE `${PROJECT_ID}.${DATASET_ID}.demand_events` ADD COLUMN IF NOT EXISTS space_id STRING;
