from copy import deepcopy
import json
from urllib.error import HTTPError

import pytest

from app.iap_job_contract import IMAGE_REPOSITORY, JOB_RESOURCE, PROJECT, PROJECT_NUMBER, WEB_SERVICE
from scripts import iap_web_release as web
from scripts import release_iap_warm as release
from scripts.release_iap_job import job_spec

IMAGE = IMAGE_REPOSITORY + "@sha256:" + "a" * 64
NEXT = IMAGE_REPOSITORY + "@sha256:" + "b" * 64
JOB = IMAGE_REPOSITORY + "@sha256:" + "c" * 64
WEB_REV = WEB_SERVICE + "-94d5c59-ffd71630"
WORKER_REV = release.WORKER_NAME + "-00001-abc"


def numeric(resource):
    return resource.replace(f"projects/{PROJECT}/", f"projects/{PROJECT_NUMBER}/", 1)


class Provider:
    """Cloud Run v2 uses resource paths, short traffic revision names and string generations."""

    def __init__(self):
        self.write_calls = []
        self.readers = {WEB_REV: None}
        self.targets = [{"revision": WEB_REV, "percent": 100, "tag": "candidate"}]
        self.worker = self.revision = self.heartbeat = None
        self.policy = {"version": 1, "etag": "BwY1AAA=", "bindings": [
            {"role": "roles/run.viewer", "members": ["group:operators@example.org"]}]}
        self.queue = {"name": numeric(release.QUEUE_RESOURCE), "state": "RUNNING",
                      "rateLimits": {"maxConcurrentDispatches": 2},
                      "retryConfig": {"maxAttempts": 12, "maxRetryDuration": "1800s",
                                      "minBackoff": "1s", "maxBackoff": "60s", "maxDoublings": 5}}

    def tasks(self, method, path):
        assert (method, path) == ("GET", release.QUEUE_RESOURCE)
        return deepcopy(self.queue)

    def scheduler(self, method, path, body=None):
        if method == "GET" and path == release.HEARTBEAT:
            if not self.heartbeat:
                raise HTTPError(path, 404, "missing", {}, None)
            return deepcopy(self.heartbeat)
        if method == "POST" and path == release.HEARTBEAT.rsplit("/", 1)[0]:
            assert not self.heartbeat
            self.write_calls.append((method, path))
            self.heartbeat = {**body, "state": "ENABLED", "name": numeric(body["name"])}
            return deepcopy(self.heartbeat)
        pytest.fail(f"unexpected scheduler API {method} {path}")

    def run(self, method, path, body=None):
        if method != "GET":
            self.write_calls.append((method, path))
        if path == JOB_RESOURCE and method == "GET":
            return dict(job_spec(JOB), generation="1", observedGeneration="1", etag="etag",
                        terminalCondition={"state": "CONDITION_SUCCEEDED"})
        if path == release.WEB_RESOURCE and method == "GET":
            return {"name": numeric(path), "trafficStatuses": self.targets, "generation": "12",
                    "observedGeneration": "12", "terminalCondition": {"state": "CONDITION_SUCCEEDED"}}
        if path.startswith(release.WEB_RESOURCE + "/revisions/") and method == "GET":
            pin = self.readers[path.rsplit("/", 1)[1]]
            env = [{"name": release.MODE, "value": "tasks"}, {"name": release.PIN, "value": pin}] if pin else []
            return {"name": numeric(path), "containers": [{"env": env}]}
        if path == release.WORKER_RESOURCE and method == "GET":
            if self.worker:
                return deepcopy(self.worker)
            raise HTTPError(path, 404, "missing", {}, None)
        if path.endswith("/services?serviceId=" + release.WORKER_NAME) and method == "POST":
            assert "name" not in body and not self.worker
            canonical = numeric(release.WORKER_RESOURCE)
            self.worker = {**body, "name": canonical, "generation": "1", "observedGeneration": "1",
                           "latestReadyRevision": canonical + "/revisions/" + WORKER_REV,
                           "latestCreatedRevision": canonical + "/revisions/" + WORKER_REV,
                           "uri": "https://oura-navi-monitor-iap-worker-abcdef-uc.a.run.app",
                           "terminalCondition": {"type": "Ready", "state": "CONDITION_SUCCEEDED"},
                           "trafficStatuses": [{"type": "TRAFFIC_TARGET_ALLOCATION_TYPE_LATEST",
                                                "revision": WORKER_REV, "percent": 100}]}
            self.revision = {**body["template"], "name": canonical + "/revisions/" + WORKER_REV,
                             "conditions": [{"type": "Ready", "state": "CONDITION_SUCCEEDED"}]}
            return {"done": True}
        if method == "GET" and path == release.WORKER_RESOURCE + "/revisions/" + WORKER_REV:
            return deepcopy(self.revision)
        if method == "GET" and path == release.WORKER_RESOURCE + ":getIamPolicy?options.requestedPolicyVersion=3":
            return deepcopy(self.policy)
        if method == "POST" and path == release.WORKER_RESOURCE + ":setIamPolicy":
            assert body["policy"]["etag"] == self.policy["etag"]
            self.policy = body["policy"]
            self.policy["etag"] = "BwY1BBB="
            return deepcopy(self.policy)
        pytest.fail(f"unexpected cloud API {method} {path}")


def test_first_candidate_creates_private_worker_then_grants_only_its_oidc_invoker():
    cloud = Provider()
    assert release.prepare(cloud.run, cloud.tasks, cloud.scheduler, IMAGE, JOB) == IMAGE
    assert [path.split("/")[-1] for _, path in cloud.write_calls] == [
        "services?serviceId=" + release.WORKER_NAME, release.WORKER_NAME + ":setIamPolicy", "jobs"]
    assert cloud.policy["bindings"][0]["role"] == "roles/run.viewer"
    assert cloud.policy["bindings"][1] == {"role": "roles/run.invoker", "members": [release.INVOKER]}
    assert release.check_warm(cloud.run, cloud.tasks, cloud.scheduler, IMAGE) == cloud.worker["uri"]
    cloud.write_calls.clear()
    assert release.prepare(cloud.run, cloud.tasks, cloud.scheduler, IMAGE, JOB) == IMAGE
    assert not cloud.write_calls


def test_later_build_recovers_existing_pin_even_when_only_zero_percent_candidate_uses_it():
    cloud = Provider()
    release.prepare(cloud.run, cloud.tasks, cloud.scheduler, IMAGE, JOB)
    cloud.write_calls.clear()
    candidate = WEB_SERVICE + "-staged-aaa"
    cloud.targets = [{"revision": WEB_REV, "percent": 100}, {"revision": candidate, "tag": "candidate"}]
    cloud.readers[candidate] = IMAGE
    assert release.prepare(cloud.run, cloud.tasks, cloud.scheduler, NEXT, JOB) == IMAGE
    assert not cloud.write_calls
    cloud.readers[WEB_REV] = NEXT
    with pytest.raises(ValueError, match="different IAP workers"):
        release.prepare(cloud.run, cloud.tasks, cloud.scheduler, NEXT, JOB)
    assert not cloud.write_calls


def test_interrupted_first_release_requires_reviewed_digest_for_different_build():
    cloud = Provider()
    release.prepare(cloud.run, cloud.tasks, cloud.scheduler, IMAGE, JOB)
    cloud.write_calls.clear()
    with pytest.raises(ValueError, match="image"):
        release.prepare(cloud.run, cloud.tasks, cloud.scheduler, NEXT, JOB)
    assert release.prepare(cloud.run, cloud.tasks, cloud.scheduler, NEXT, JOB, reviewed_pin=IMAGE) == IMAGE
    assert not cloud.write_calls


@pytest.mark.parametrize("drift", ["queue", "job", "missing_worker", "public", "foreign", "conditional", "admin", "missing_etag"])
def test_failures_block_candidate_before_service_or_iam_mutations(drift):
    cloud = Provider()
    expected_job = JOB
    if drift == "queue":
        cloud.queue["state"] = "PAUSED"
    elif drift == "job":
        expected_job = NEXT
    elif drift == "missing_worker":
        cloud.readers[WEB_REV] = IMAGE
    else:
        release.prepare(cloud.run, cloud.tasks, cloud.scheduler, IMAGE, JOB)
        cloud.write_calls.clear()
        binding = cloud.policy["bindings"].pop()
        if drift == "missing_etag":
            del cloud.policy["etag"]
        elif drift == "admin":
            cloud.policy["bindings"].append(dict(binding, role="roles/run.admin"))
        elif drift == "conditional":
            cloud.policy["bindings"].append(dict(binding, condition={"expression": "false"}))
        else:
            binding["members"] = ["allUsers" if drift == "public" else "user:other@example.com"]
            cloud.policy["bindings"].append(binding)
    with pytest.raises(ValueError):
        release.prepare(cloud.run, cloud.tasks, cloud.scheduler, IMAGE, expected_job)
    assert not cloud.write_calls


def test_reviewed_web_config_pins_worker_independently_of_legacy_job(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"enabled": True, "jobImage": JOB, "dispatchMode": "tasks"}))
    with pytest.raises(ValueError):
        web.web_iap_environment(path)
    env = web.web_iap_environment(path, worker_image=IMAGE)
    assert env == {web.FLAG: "true", web.IMAGE: JOB, release.MODE: "tasks", release.PIN: IMAGE}
    readback = [{"name": key, "value": value} for key, value in {**web.ROSTER_SOURCE, **env}.items()]
    web.verify_web_readback(readback, env)
    with pytest.raises(ValueError, match=release.PIN):
        web.verify_web_readback(readback[:-1], env)
    with pytest.raises(ValueError, match="duplicate"):
        web.verify_source_template((web.ROOT / "deploy/cloudrun.env.yaml").read_text() + '\n' + release.MODE + ': "job"', env)


@pytest.mark.parametrize("drift", ["wrong_target", "wrong_account", "wrong_audience", "paused", "too_frequent", "body", "header"])
def test_existing_outbox_timer_is_read_only_and_must_match_exactly(drift):
    cloud = Provider()
    release.prepare(cloud.run, cloud.tasks, cloud.scheduler, IMAGE, JOB)
    cloud.write_calls.clear()
    target = cloud.heartbeat["httpTarget"]
    if drift == "wrong_target":
        target["uri"] += "?op=wrong"
    elif drift == "wrong_account":
        target["oidcToken"]["serviceAccountEmail"] = "other"
    elif drift == "wrong_audience":
        target["oidcToken"]["audience"] += release.HEARTBEAT_ROUTE
    elif drift == "paused":
        cloud.heartbeat["state"] = "PAUSED"
    elif drift == "body":
        target["body"] = "aGVsbG8="
    elif drift == "header":
        target["headers"] = {"Authorization": "unreviewed"}
    else:
        cloud.heartbeat["schedule"] = "* * * * *"
    with pytest.raises(ValueError, match="outbox schedule"):
        release.prepare(cloud.run, cloud.tasks, cloud.scheduler, IMAGE, JOB)
    assert not cloud.write_calls


def test_interrupted_bootstrap_resumes_after_scheduler_permission_is_restored():
    cloud = Provider()
    def denied(method, path, body=None):
        raise HTTPError(path, 403, "permission", {}, None)
    with pytest.raises(HTTPError):
        release.prepare(cloud.run, cloud.tasks, denied, IMAGE, JOB)
    cloud.write_calls.clear()
    assert release.prepare(cloud.run, cloud.tasks, cloud.scheduler, IMAGE, JOB) == IMAGE
    assert cloud.write_calls == [("POST", release.HEARTBEAT.rsplit("/", 1)[0])]

def test_release_does_not_reverse_an_operator_revocation_on_a_serving_worker():
    cloud = Provider()
    release.prepare(cloud.run, cloud.tasks, cloud.scheduler, IMAGE, JOB)
    cloud.readers[WEB_REV] = IMAGE
    cloud.policy["bindings"].pop()
    cloud.write_calls.clear()
    with pytest.raises(ValueError, match="Missing dedicated"):
        release.prepare(cloud.run, cloud.tasks, cloud.scheduler, NEXT, JOB)
    assert not cloud.write_calls
