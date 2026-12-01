"""Serve the real Monitor roster and IAP worker on loopback, with an in-memory IAP policy."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from json import dumps
import os
from pathlib import Path
from threading import Lock
from time import monotonic, sleep
from unittest.mock import patch
from urllib.parse import urlsplit

import uvicorn
from fastapi.testclient import TestClient
from requests import Response

from app.dependencies import get_user_directory_repository, get_user_management_service
from app import iap_worker_service
from app.iap_job_contract import IMAGE_REPOSITORY, PROJECT_NUMBER, REGION
from app.iap_warm_contract import DISPATCH_ACCOUNT, QUEUE_NAME, QUEUE_RESOURCE, WORKER_NAME, WORKER_RESOURCE
from app.iap_warm_dispatch import QUEUE_URL, SERVICE_URL, WarmIapDispatcher
from app.repositories.iap_policy import ACCESSOR, POLICY_URL, LcsIapPolicy
from app.services.user_management import UserManagementService
from e2e.local_browser_server import local_app
from scripts.release_iap_warm import worker_spec


class LocalPolicy:
    def __init__(self, ledger):
        self.ledger = ledger
        self.lock = Lock()
        self.policy = {"version": 3, "etag": "0", "bindings": [{"role": ACCESSOR, "members": [
            "group:unchanged@example.invalid", "user:existing@example.invalid"]}]}
        self.events = []
        self.started = monotonic()
        self.timeline = []

    def snapshot(self):
        with self.lock:
            return {"policy": deepcopy(self.policy), "events": list(self.events), "timeline": list(self.timeline)}

    def post(self, url, *, json: dict, **_):
        # Match the production adapter's exact URL. Never forward a request.
        with self.lock:
            status = 200
            if url == POLICY_URL + ":getIamPolicy":
                assert json == {"options": {"requestedPolicyVersion": 3}}
                self.events.append("read")
            elif url == POLICY_URL + ":setIamPolicy":
                policy = json["policy"]
                if policy["etag"] != self.policy["etag"]:
                    status = 409
                elif self.ledger.with_suffix(".deny").exists():
                    status = 403
                    self.events.append("denied")
                else:
                    self.policy = deepcopy(policy)
                    self.policy["etag"] = str(int(policy["etag"]) + 1)
                    self.events.append("write")
            else:
                raise AssertionError(url)
            self.timeline.append({"event": self.events[-1], "elapsed": round(monotonic() - self.started, 3)})
            response = Response()
            response.status_code = status
            response._content = dumps(self.policy).encode()
            return response


def main():
    ledger = Path(os.environ["MONITOR_IAP_FIXTURE_LEDGER"])
    app = local_app(presentation="fresh")
    directory = app.dependency_overrides[get_user_directory_repository]()
    backend = LocalPolicy(ledger)
    policy = LcsIapPolicy(backend)
    # The fake provider should measure the real workflow without introducing
    # a blocking filesystem write in each simulated IAM read and write.
    app.add_api_route("/__fixture__/policy", backend.snapshot, methods=["GET"])
    image = IMAGE_REPOSITORY + "@sha256:" + "a" * 64
    uri = f"https://{WORKER_NAME}-{PROJECT_NUMBER}.{REGION}.run.app"
    short_revision = WORKER_NAME + "-fixture"
    ready = {"type": "Ready", "state": "CONDITION_SUCCEEDED"}
    spec = worker_spec(image)

    @contextmanager
    def local_processor():
        yield (lambda operation_id: directory.iap_queue.process_operation(operation_id, policy),
               lambda: directory.iap_queue.recover_stale(policy))

    @contextmanager
    def local_session():
        yield transport

    def response(status, data):
        reply = Response()
        reply.status_code = status
        reply._content = dumps(data).encode()
        return reply

    class LocalTasks:
        def get(self, url, **_):
            fault = ledger.with_suffix(".misconfigured")
            problem = fault.read_text() if fault.exists() else ""
            if url == QUEUE_URL:
                data = {"name": QUEUE_RESOURCE, "state": "RUNNING", "rateLimits": {"maxConcurrentDispatches": 2},
                        "retryConfig": {"maxAttempts": 20, "minBackoff": "1s", "maxBackoff": "60s", "maxDoublings": 5}}
            elif url == SERVICE_URL + ":getIamPolicy?options.requestedPolicyVersion=3":
                data = {"bindings": [{"role": "roles/run.invoker", "members": ["serviceAccount:" + DISPATCH_ACCOUNT]}]}
                if problem == "invoker":
                    data["bindings"] = []
            elif url == SERVICE_URL:
                data = {**spec, "name": WORKER_RESOURCE, "uri": uri, "generation": "1", "observedGeneration": "1",
                        "latestCreatedRevision": short_revision, "latestReadyRevision": short_revision,
                        "trafficStatuses": [{"revision": short_revision, "percent": 100}], "terminalCondition": ready}
                if problem == "job":
                    data["name"] += "-wrong"
            elif url == SERVICE_URL + "/revisions/" + short_revision:
                data = {**deepcopy(spec["template"]), "name": WORKER_RESOURCE + "/revisions/" + short_revision,
                        "conditions": [ready]}
                if problem == "account":
                    data["serviceAccount"] = "other@example.invalid"
                if problem == "database":
                    entries = data["containers"][0]["env"]
                    next(e for e in entries if e["name"] == "MONITOR_FIRESTORE_DATABASE")["value"] = "wrong"
            else:
                raise AssertionError(url)
            return response(200, data)

        def post(self, url, *, json, **_):
            assert url == QUEUE_URL + "/tasks"
            if ledger.with_suffix(".no-wake").exists():
                return response(503, {})
            task = json["task"]
            with tasks_lock:
                if task["name"] in deliveries:
                    return response(409, {"error": {"status": "ALREADY_EXISTS"}})
                deliveries[task["name"]] = executor.submit(deliver, task)
            return response(200, {"name": task["name"]})

    def deliver(task):
        http = task["httpRequest"]
        assert http["oidcToken"]["audience"] == uri and http["url"].startswith(uri + "/")
        headers = {"X-CloudTasks-QueueName": QUEUE_NAME, "X-CloudTasks-TaskName": task["name"].rsplit("/", 1)[1]}
        deadline = monotonic() + 90
        while monotonic() < deadline:
            if not ledger.with_suffix(".pause").exists():
                reply = client.request(http["httpMethod"], urlsplit(http["url"]).path, headers=headers)
                if reply.status_code == 204:
                    return
                assert reply.status_code == 503, reply.text
            sleep(.1)
        raise TimeoutError("Local task delivery did not finish")

    tasks_lock, deliveries = Lock(), {}
    transport = LocalTasks()
    dispatch = WarmIapDispatcher(local_session, lambda: None, image)
    with patch.object(iap_worker_service, "production_processor", local_processor), TestClient(iap_worker_service.app) as client, ThreadPoolExecutor(max_workers=2) as executor:
        management = UserManagementService(directory=directory, iap_wake=dispatch, iap_readiness=dispatch.check_ready)
        app.dependency_overrides[get_user_management_service] = lambda: management
        uvicorn.run(app, host="127.0.0.1", port=int(os.environ["MONITOR_LOCAL_PORT"]))
        for delivery in deliveries.values():
            delivery.result()
        ledger.write_text(dumps(backend.snapshot(), indent=2))


if __name__ == "__main__":
    main()
