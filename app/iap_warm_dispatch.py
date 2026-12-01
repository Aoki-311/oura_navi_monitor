"""Dispatch a durable Monitor operation to the private, warm IAP worker."""
import re

from google.auth.exceptions import GoogleAuthError
import requests

from app.iap_job_contract import PROJECT, PROJECT_NUMBER
from app.iap_warm_contract import (
    DISPATCH_ACCOUNT, QUEUE_RESOURCE, WORKER_RESOURCE, has_worker_invoker, ready_revision_name,
    validate_task_queue, validate_warm_service, validate_worker_uri,
)

QUEUE_URL = "https://cloudtasks.googleapis.com/v2/" + QUEUE_RESOURCE
SERVICE_URL = "https://run.googleapis.com/v2/" + WORKER_RESOURCE
WORKER_POLICY_URL = SERVICE_URL + ":getIamPolicy?options.requestedPolicyVersion=3"


def task_request(uri, operation_id, generation):
    validate_worker_uri(uri)
    if (not isinstance(operation_id, str) or not re.fullmatch(r"[a-f0-9]{32}", operation_id)
            or type(generation) is not int or generation < 1):
        raise ValueError("Invalid IAP operation or dispatch generation")
    return {"task": {
        "name": f"{QUEUE_RESOURCE}/tasks/iap-{operation_id}-{generation}",
        "dispatchDeadline": "120s",
        "httpRequest": {"httpMethod": "POST", "url": f"{uri}/tasks/iap/{operation_id}",
                        "oidcToken": {"serviceAccountEmail": DISPATCH_ACCOUNT, "audience": uri}},
    }}


def _get(http, url):
    response = http.get(url, timeout=(3, 8), allow_redirects=False)
    if response.status_code != 200:
        raise RuntimeError("権限を反映するサービスの設定を読み取れません。")
    payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError("Malformed IAP readiness response")
    return payload


class WarmIapDispatcher:
    def __init__(self, session_factory, verify_identity, expected_image):
        self._session = session_factory
        self._verify_identity = verify_identity
        self._image = expected_image
        self._uri = None

    def check_ready(self):
        """Always check the current revision and queue before accepting a roster edit."""
        self._uri = None
        try:
            self._verify_identity()
            with self._session() as http:
                validate_task_queue(_get(http, QUEUE_URL))
                service = _get(http, SERVICE_URL)
                if not has_worker_invoker(_get(http, WORKER_POLICY_URL)):
                    raise ValueError("Missing dedicated IAP worker invoker")
                name = ready_revision_name(service)
                revision = _get(http, f"{SERVICE_URL}/revisions/{name}")
                uri = validate_warm_service(service, revision, expected_image=self._image)
                self._uri = uri
                return uri
        except (requests.RequestException, GoogleAuthError, ValueError, TypeError, AttributeError) as exc:
            raise RuntimeError("アクセス権の反映に必要なサービスの設定を確認してください。") from exc

    def __call__(self, operation_id, generation):
        uri = self._uri or self.check_ready()
        request = task_request(uri, operation_id, generation)
        with self._session() as http:
            response = http.post(QUEUE_URL + "/tasks", json=request, timeout=(3, 8), allow_redirects=False)
            payload = response.json()
        name = request["task"]["name"]
        numeric_name = name.replace(f"projects/{PROJECT}/", f"projects/{PROJECT_NUMBER}/", 1)
        if response.status_code in (200, 201) and payload.get("name") in (name, numeric_name):
            return
        # The same durable receipt and generation produce the same task, even
        # when the original createTasks response was lost in transit.
        if response.status_code == 409 and (payload.get("error") or {}).get("status") == "ALREADY_EXISTS":
            return
        raise RuntimeError("アクセス権の処理を開始できたか確認できません。")
