"""Reconcile queued Monitor roster changes with the production LCS IAP policy."""
import os

from google.auth.compute_engine import Credentials
from google.auth.transport.requests import AuthorizedSession
from google.cloud import firestore
import requests

from app.repositories.iap_policy import LcsIapPolicy


PROJECT = "lcs-developer-483404"
JOB_NAME = "oura-navi-monitor-iap"
JOB_URL = f"https://run.googleapis.com/v2/projects/{PROJECT}/locations/us-central1/jobs/{JOB_NAME}:run"
JOB_ACCOUNT = f"oura-navi-monitor@{PROJECT}.iam.gserviceaccount.com"
METADATA = "http://metadata.google.internal/computeMetadata/v1/"


def _runtime_session():
    return AuthorizedSession(Credentials(scopes=["https://www.googleapis.com/auth/cloud-platform"]))


def wake_iap_job():
    # Local servers and tests inject their own wake function.
    if os.environ.get("K_SERVICE") != "oura-navi-monitor":
        raise RuntimeError("IAP 同期 Job は本番 Monitor から起動してください。")
    with _runtime_session() as http:
        response = http.post(JOB_URL, json={}, timeout=(3, 8), allow_redirects=False)
        if response.status_code not in (200, 202):
            raise RuntimeError("IAP 同期 Job の起動を確認できません。再試行してください。")


def _metadata_value(path):
    response = requests.get(METADATA + path, headers={"Metadata-Flavor": "Google"},
                            timeout=3, allow_redirects=False)
    if response.status_code != 200 or response.headers.get("Metadata-Flavor") != "Google":
        raise RuntimeError("IAP 同期 Job の実行環境を確認できません。")
    return response.text.strip()


def require_roster_source(settings):
    if (settings.monitor_project_id != PROJECT or settings.monitor_firestore_database != "lcs-user-data"
            or settings.monitor_firestore_user_collection != "monitor_users"):
        raise RuntimeError("本番 Monitor の名簿の保存先を確認してください。")


def web_dispatcher(settings):
    if (not settings.monitor_iap_roster_sync_enabled
            or os.environ.get("K_SERVICE") != "oura-navi-monitor"
            or os.environ.get("FIRESTORE_EMULATOR_HOST")):
        return None
    require_roster_source(settings)
    return wake_iap_job


def main():
    if (os.environ.get("CLOUD_RUN_JOB") != JOB_NAME or os.environ.get("FIRESTORE_EMULATOR_HOST")
            or _metadata_value("project/project-id") != PROJECT
            or _metadata_value("instance/service-accounts/default/email") != JOB_ACCOUNT
            or _metadata_value("instance/region") != "projects/643644246736/regions/us-central1"):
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
