#!/usr/bin/env bash
set -euo pipefail

PROJECT_ID=""
TRIGGER_REGION="us-central1"
TRIGGER_NAME="oura-navi-monitor"
REPO_OWNER="Aoki-311"
REPO_NAME="oura_navi_monitor"
BRANCH_PATTERN="^main$"
SERVICE_ACCOUNT=""
IAP_AUDIENCE=""
EXPORT_BUCKET=""
APPLY="false"
CREDENTIAL_FILE=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --project) PROJECT_ID="$2"; shift 2 ;;
    --region) TRIGGER_REGION="$2"; shift 2 ;;
    --name) TRIGGER_NAME="$2"; shift 2 ;;
    --repo-owner) REPO_OWNER="$2"; shift 2 ;;
    --repo-name) REPO_NAME="$2"; shift 2 ;;
    --branch-pattern) BRANCH_PATTERN="$2"; shift 2 ;;
    --service-account) SERVICE_ACCOUNT="$2"; shift 2 ;;
    --iap-audience) IAP_AUDIENCE="$2"; shift 2 ;;
    --export-bucket) EXPORT_BUCKET="$2"; shift 2 ;;
    --credential-file) CREDENTIAL_FILE="$2"; shift 2 ;;
    --apply) APPLY="true"; shift ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

[[ -n "${PROJECT_ID}" && -n "${SERVICE_ACCOUNT}" ]] || {
  echo "--project and exact build --service-account are required" >&2
  exit 2
}
BUILD_SERVICE_ACCOUNT_EMAIL="${SERVICE_ACCOUNT##*/}"
[[ "${BUILD_SERVICE_ACCOUNT_EMAIL}" =~ ^[a-z0-9-]+@${PROJECT_ID}\.iam\.gserviceaccount\.com$ ]] || {
  echo "--service-account must identify one exact build identity in the selected project" >&2
  exit 2
}
INCLUDED_FILES="app/**,frontend/**,deploy/**,scripts/**,sql/**,tests/**,e2e/**,Dockerfile,.dockerignore,.gcloudignore,requirements.txt,requirements-dev.txt,cloudbuild.yaml,.env.example"
IGNORED_FILES="**/.venv/**,**/__pycache__/**,**/*.pyc,**/.DS_Store,docs/**,**/*.md"
echo "mode=$([[ "${APPLY}" == "true" ]] && echo apply || echo plan)"
echo "project=${PROJECT_ID} region=${TRIGGER_REGION} trigger=${TRIGGER_NAME}"
echo "repo=${REPO_OWNER}/${REPO_NAME} branch=${BRANCH_PATTERN} service_account=${SERVICE_ACCOUNT}"
if [[ "${APPLY}" != "true" ]]; then
  exit 0
fi

if [[ ! "${IAP_AUDIENCE}" =~ ^/projects/[1-9][0-9]*/(global/backendServices/[1-9][0-9]*|locations/us-central1/services/oura-navi-monitor)$ ]] ||
   [[ ! "${EXPORT_BUCKET}" =~ ^[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]$ || "${EXPORT_BUCKET}" == "lcs_rag_source" || "${EXPORT_BUCKET}" == "misw_rag_source" ]]; then
  echo "--iap-audience and --export-bucket are required for candidate Web configuration" >&2
  exit 2
fi
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
python3 "${ROOT_DIR}/scripts/credential_preflight.py" \
  --credential-file "${CREDENTIAL_FILE}"
command -v gcloud >/dev/null 2>&1 || { echo "gcloud not found" >&2; exit 2; }
source "${ROOT_DIR}/scripts/credential_shell.sh"
monitor_install_google_credential_wrappers "${CREDENTIAL_FILE}"

trigger_id="$(
  gcloud --project="${PROJECT_ID}" builds triggers list \
    --region="${TRIGGER_REGION}" \
    --filter="name=${TRIGGER_NAME}" \
    --format="value(id)" \
    | head -n 1
)"

common_args=(
  --project="${PROJECT_ID}"
  --region="${TRIGGER_REGION}"
  --description="CI creates an approval-gated, no-traffic OurA Navi Monitor candidate"
  --repo-owner="${REPO_OWNER}"
  --repo-name="${REPO_NAME}"
  --branch-pattern="${BRANCH_PATTERN}"
  --build-config="cloudbuild.yaml"
  --included-files="${INCLUDED_FILES}"
  --ignored-files="${IGNORED_FILES}"
  --service-account="${SERVICE_ACCOUNT}"
  --substitutions="_MONITOR_IAP_AUDIENCE=${IAP_AUDIENCE},_MONITOR_EXPORT_BUCKET=${EXPORT_BUCKET}"
  --include-logs-with-status
  --require-approval
)

if [[ -n "${trigger_id}" ]]; then
  gcloud builds triggers update github "${trigger_id}" "${common_args[@]}"
else
  gcloud builds triggers create github --name="${TRIGGER_NAME}" "${common_args[@]}"
fi
