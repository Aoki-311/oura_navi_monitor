from contextlib import nullcontext
from copy import deepcopy

import pytest

from app.iap_job_contract import (
    IMAGE_REPOSITORY, JOB_ACCOUNT, JOB_ENV, PROJECT, PROJECT_NUMBER, WEB_ACCOUNT, WEB_SERVICE,
)
from app.iap_warm_contract import (
    DISPATCH_ACCOUNT, QUEUE_RESOURCE, WORKER_ARGS, WORKER_COMMAND, WORKER_NAME, WORKER_RESOURCE,
    validate_task_queue, validate_warm_service,
)
from app.iap_warm_dispatch import QUEUE_URL, SERVICE_URL, WORKER_POLICY_URL, WarmIapDispatcher, task_request
from app.jobs.iap_access import web_dispatcher
from app.settings import Settings


IMAGE = IMAGE_REPOSITORY + "@sha256:" + "c" * 64
OP = "0123456789abcdef" * 2
URI = f"https://{WORKER_NAME}-{PROJECT_NUMBER}.us-central1.run.app"
REV = WORKER_NAME + "-00001-abc"


def valid_queue():
    return {"name": QUEUE_RESOURCE, "state": "RUNNING", "rateLimits": {"maxConcurrentDispatches": 2},
            "retryConfig": {"maxAttempts": 12, "minBackoff": "1s", "maxBackoff": "60s",
                            "maxDoublings": 5, "maxRetryDuration": "1800s"}}


def valid_service():
    return {"name": WORKER_RESOURCE, "ingress": "INGRESS_TRAFFIC_INTERNAL_ONLY", "uri": URI,
            "generation": "1", "observedGeneration": "1", "terminalCondition": {"state": "CONDITION_SUCCEEDED"},
            "scaling": {"minInstanceCount": 1, "maxInstanceCount": 2},
            "latestReadyRevision": WORKER_RESOURCE + "/revisions/" + REV, "latestCreatedRevision": REV,
            "trafficStatuses": [{"percent": 100, "revision": REV}]}


def valid_revision():
    return {"name": WORKER_RESOURCE + "/revisions/" + REV, "timeout": "120s", "serviceAccount": JOB_ACCOUNT,
            "conditions": [{"type": "Ready", "state": "CONDITION_SUCCEEDED"}], "maxInstanceRequestConcurrency": 1,
            "containers": [{"command": WORKER_COMMAND, "args": WORKER_ARGS, "image": IMAGE,
                            "resources": {"cpuIdle": True, "limits": {"cpu": "1", "memory": "512Mi"}},
                            "startupProbe": {"httpGet": {"path": "/healthz"}},
                            "env": [{"name": k, "value": v} for k, v in JOB_ENV.items()]}]}


class Response:
    def __init__(self, code, payload):
        self.status_code = code
        self.payload = payload

    def json(self):
        return self.payload


class Transport:
    def __init__(self):
        self.calls = []
        self.resources = {QUEUE_URL: valid_queue(), SERVICE_URL: valid_service(),
                          WORKER_POLICY_URL: {"bindings": [{"role": "roles/run.invoker",
                                                           "members": ["serviceAccount:" + DISPATCH_ACCOUNT]}]},
                          SERVICE_URL + "/revisions/" + REV: valid_revision()}
        self.response = None

    def get(self, url, *, timeout, allow_redirects):
        assert timeout and not allow_redirects
        self.calls.append(("GET", url))
        return Response(200, self.resources[url])

    def post(self, url, *, json, timeout, allow_redirects):
        assert timeout and not allow_redirects
        self.calls.append(("POST", url, deepcopy(json)))
        return self.response or Response(200, {"name": json["task"]["name"]})


def test_readonly_preflight_and_targeted_deduplicated_submission():
    http = Transport()
    worker = WarmIapDispatcher(lambda: nullcontext(http), lambda: None, IMAGE)
    worker.check_ready()
    assert http.calls == [("GET", url) for url in http.resources]
    worker(OP, 1)
    assert http.calls[-1] == ("POST", QUEUE_URL + "/tasks", task_request(URI, OP, 1))
    request = http.calls[-1][2]["task"]
    assert request["name"] == QUEUE_RESOURCE + "/tasks/iap-" + OP + "-1"
    assert request["httpRequest"] == {"httpMethod": "POST", "url": URI + "/tasks/iap/" + OP,
                                       "oidcToken": {"audience": URI, "serviceAccountEmail": DISPATCH_ACCOUNT}}
    http.response = Response(409, {"error": {"status": "ALREADY_EXISTS"}})
    worker(OP, 1)
    assert http.calls[-1] == http.calls[-2]
    http.response = None
    worker(OP, 2)
    assert http.calls[-1][2]["task"]["name"] == QUEUE_RESOURCE + "/tasks/iap-" + OP + "-2"


@pytest.mark.parametrize("code,payload", [(409, {}), (409, {"error": {"status": "ABORTED"}}),
                                         (200, {"name": "other"}), (403, {}), (302, {})])
def test_ambiguous_or_denied_submission_is_not_acknowledged(code, payload):
    http = Transport()
    http.response = Response(code, payload)
    worker = WarmIapDispatcher(lambda: nullcontext(http), lambda: None, IMAGE)
    with pytest.raises(RuntimeError):
        worker(OP, 1)


@pytest.mark.parametrize("updates", [{"name": QUEUE_RESOURCE.replace(PROJECT, "other")}, {"state": "PAUSED"},
                                     {"httpTarget": {"uriOverride": {"host": "other"}}},
                                     {"appEngineRoutingOverride": {"service": "other"}},
                                     {"retryConfig": {"maxAttempts": 1}},
                                     {"retryConfig": {**valid_queue()["retryConfig"], "maxAttempts": -1}}, {"rateLimits": {"maxConcurrentDispatches": 20}}])
def test_rejects_wrong_or_unrecoverable_queue(updates):
    with pytest.raises(ValueError):
        validate_task_queue({**valid_queue(), **updates})


@pytest.mark.parametrize("updates", [{"uri": "https://example.run.app"}, {"uri": URI + "/override"},
                                     {"generation": "2"}, {"ingress": "INGRESS_TRAFFIC_ALL"},
                                     {"invokerIamDisabled": True}, {"defaultUriDisabled": True}, {"iapEnabled": True},
                                     {"latestReadyRevision": "wrong"}, {"reconciling": True},
                                     {"trafficStatuses": [{"revision": REV, "percent": 100, "tag": "other"}]},
                                     {"scaling": {"minInstanceCount": 0, "maxInstanceCount": 2}}])
def test_rejects_wrong_unready_or_shared_service(updates):
    with pytest.raises(ValueError):
        validate_warm_service({**valid_service(), **updates}, valid_revision(), expected_image=IMAGE)


@pytest.mark.parametrize("location,updates", [
    ("revision", {"name": WORKER_RESOURCE.replace(PROJECT, "other") + "/revisions/" + REV}),
    ("revision", {"serviceAccount": WEB_ACCOUNT}), ("revision", {"conditions": []}),
    ("container", {"image": IMAGE.replace("c" * 64, "b" * 64)}), ("container", {"command": ["sh"]}),
    ("container", {"env": [{"name": "MONITOR_FIRESTORE_DATABASE", "value": "(default)"}]}),
    ("container", {"resources": {"cpuIdle": False}}), ("container", {"startupProbe": {"tcpSocket": {"port": 8080}}}),
])
def test_misdirected_or_unready_revision_blocks_preflight(location, updates):
    http = Transport()
    revision = http.resources[SERVICE_URL + "/revisions/" + REV]
    target = revision if location == "revision" else revision["containers"][0]
    target.update(updates)
    worker = WarmIapDispatcher(lambda: nullcontext(http), lambda: None, IMAGE)
    with pytest.raises(RuntimeError):
        worker.check_ready()
    assert all(call[0] == "GET" for call in http.calls)


@pytest.mark.parametrize("op,generation", [(OP + "/other", 1), (OP, 0), (OP, -1), (OP, True), (OP, "1")])
def test_rejects_malformed_dispatch_identity(op, generation):
    with pytest.raises(ValueError):
        task_request(URI, op, generation)


def test_web_mode_and_worker_pin_are_checked(monkeypatch):
    monkeypatch.setenv("K_SERVICE", WEB_SERVICE)
    monkeypatch.delenv("FIRESTORE_EMULATOR_HOST", raising=False)
    config = Settings(monitor_iap_roster_sync_enabled=True, monitor_iap_job_image=IMAGE,
                      monitor_allow_unverified_local=False, monitor_iap_dispatch_mode="tasks",
                      monitor_iap_worker_image=IMAGE)
    assert isinstance(web_dispatcher(config), WarmIapDispatcher)
    for changed in [{"monitor_iap_dispatch_mode": "wrong"}, {"monitor_iap_dispatch_mode": "job"}, {"monitor_iap_worker_image": ""},
                    {"monitor_firestore_database": "wrong"}]:
        with pytest.raises(RuntimeError):
            web_dispatcher(config.model_copy(update=changed))


@pytest.mark.parametrize("bindings", [
    [], [{"role": "roles/run.invoker", "members": ["serviceAccount:wrong@example.com"]}],
    [{"role": "roles/run.invoker", "members": ["allAuthenticatedUsers"]}],
    [{"role": "roles/run.invoker", "members": ["serviceAccount:" + DISPATCH_ACCOUNT],
      "condition": {"expression": "false"}}],
])
def test_removed_public_or_conditional_invoker_blocks_next_change_before_queue(bindings):
    http = Transport()
    worker = WarmIapDispatcher(lambda: nullcontext(http), lambda: None, IMAGE)
    worker.check_ready()
    http.resources[WORKER_POLICY_URL] = {"bindings": bindings}
    with pytest.raises(RuntimeError):
        worker.check_ready()
    with pytest.raises(RuntimeError):
        worker(OP, 1)
    assert all(call[0] == "GET" for call in http.calls)
