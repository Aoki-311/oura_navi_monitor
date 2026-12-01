"""Reconcile queued Monitor roster changes with the production LCS IAP policy."""
import os

from google.auth.compute_engine import Credentials
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession
from google.cloud import firestore
import requests

from app.iap_job_contract import (
    JOB_ACCOUNT, JOB_NAME, JOB_RESOURCE, PROJECT, PROJECT_NUMBER, REGION, ROSTER_COLLECTION,
    ROSTER_DATABASE, WEB_ACCOUNT, WEB_SERVICE, validate_iap_job, validate_iap_job_image,
)
from app.iap_warm_dispatch import WarmIapDispatcher
from app.repositories.iap_policy import LcsIapPolicy


JOB_URL = "https://run.googleapis.com/v2/" + JOB_RESOURCE
METADATA = "http://metadata.google.internal/computeMetadata/v1/"


def _runtime_session():
    return AuthorizedSession(Credentials(scopes=["https://www.googleapis.com/auth/cloud-platform"]))


def _metadata_value(path):
    response = requests.get(METADATA + path, headers={"Metadata-Flavor": "Google"},
                            timeout=3, allow_redirects=False)
    if response.status_code != 200 or response.headers.get("Metadata-Flavor") != "Google":
        raise RuntimeError("IAP 同期 Job の実行環境を確認できません。")
    return response.text.strip()


def require_roster_source(settings):
    if (settings.monitor_project_id != PROJECT or settings.monitor_firestore_database != ROSTER_DATABASE
            or settings.monitor_firestore_user_collection != ROSTER_COLLECTION):
        raise RuntimeError("本番 Monitor の名簿の保存先を確認してください。")


def _require_web_settings(settings):
    if (not settings.monitor_iap_roster_sync_enabled or os.environ.get("K_SERVICE") != WEB_SERVICE
            or os.environ.get("FIRESTORE_EMULATOR_HOST") or settings.monitor_allow_unverified_local):
        raise RuntimeError("本番 Monitor の IAP 連携設定を確認してください。")
    require_roster_source(settings)
    try:
        validate_iap_job_image(settings.monitor_iap_job_image)
    except ValueError as exc:
        raise RuntimeError("IAP 同期 Job のイメージ設定を確認してください。") from exc


def _verify_web_identity():
    if (_metadata_value("project/project-id") != PROJECT
            or _metadata_value("instance/region") != f"projects/{PROJECT_NUMBER}/regions/{REGION}"
            or _metadata_value("instance/service-accounts/default/email") != WEB_ACCOUNT):
        raise RuntimeError("本番 Monitor の実行アカウントと実行環境を確認してください。")


def _read_ready_job(http):
    from app.settings import get_settings

    try:
        settings = get_settings()
        _require_web_settings(settings)
        _verify_web_identity()
        response = http.get(JOB_URL, timeout=(3, 8), allow_redirects=False)
        if response.status_code != 200:
            raise RuntimeError("IAP 同期 Job の設定を読み取れません。管理者に確認してください。")
        job = response.json()
        validate_iap_job(job, expected_image=settings.monitor_iap_job_image)
    except (requests.RequestException, GoogleAuthError, ValueError) as exc:
        raise RuntimeError("IAP 同期 Job の準備を確認できません。設定を確認してから再試行してください。") from exc
    return job["etag"]


def verify_iap_job_ready():
    """Read configuration only; called before accepting an access change."""
    with _runtime_session() as http:
        _read_ready_job(http)


def wake_iap_job(operation_id=None, generation=1):
    with _runtime_session() as http:
        # Bind this run to the configuration read back *after* queuing. If a
        # release races the request, the receipt can be retried without overrides.
        etag = _read_ready_job(http)
        response = http.post(JOB_URL + ":run", json={"etag": etag}, timeout=(3, 8), allow_redirects=False)
        if response.status_code not in (200, 202):
            raise RuntimeError("IAP 同期 Job の起動を確認できません。再試行してください。")


def web_dispatcher(settings):
    if not settings.monitor_iap_roster_sync_enabled:
        return None
    _require_web_settings(settings)
    if settings.monitor_iap_dispatch_mode == "job" and not settings.monitor_iap_worker_image:
        return wake_iap_job
    if settings.monitor_iap_dispatch_mode != "tasks":
        raise RuntimeError("IAP 連携の実行方式を確認してください。")
    try:
        validate_iap_job_image(settings.monitor_iap_worker_image)
    except ValueError as exc:
        raise RuntimeError("権限を反映するサービスのイメージ設定を確認してください。") from exc
    return WarmIapDispatcher(_runtime_session, _verify_web_identity, settings.monitor_iap_worker_image)


def main():
    if (os.environ.get("CLOUD_RUN_JOB") != JOB_NAME or os.environ.get("FIRESTORE_EMULATOR_HOST")
            or _metadata_value("project/project-id") != PROJECT
            or _metadata_value("instance/service-accounts/default/email") != JOB_ACCOUNT
            or _metadata_value("instance/region") != f"projects/{PROJECT_NUMBER}/regions/{REGION}"):
        raise RuntimeError("本番の IAP 同期 Job と実行アカウントを確認してください。")

    from app.repositories.iap_queue import IapQueue
    from app.settings import get_settings
    settings = get_settings()
    require_roster_source(settings)
    with _runtime_session() as http:
        db = firestore.Client(project=settings.monitor_project_id, database=settings.monitor_firestore_database,
                              credentials=http.credentials)
        try:
            IapQueue(db).drain(LcsIapPolicy(http))
        finally:
            db.close()


if __name__ == "__main__":
    main()
