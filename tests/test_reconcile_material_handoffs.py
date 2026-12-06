from contextlib import nullcontext
from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import pytest
from google.api_core.exceptions import FailedPrecondition

from app.jobs.material_registration import run_registration
from app.services.material_registrations import MaterialRegistrations
from app.services.material_upload_batches import StoredOwner, paths
from scripts import reconcile_material_handoffs as tool
from test_material_existing_registration_work import OriginalsCloud

LIB = next(iter(tool.CATALOG.values()))
OWNER = StoredOwner("9" * 64)
JOB = tool.WEB_SERVICE + "-rag-add-" + "a" * 16
RESOURCE = tool.PARENT + "/jobs/" + JOB


def intake():
    return tool.Intake(f"gs://{LIB.bucket}/{paths(LIB, OWNER)}/registrations/{uuid4()}.json")


def execution(scope, token, suffix, state):
    return {"name": RESOURCE + "/executions/" + JOB + "-" + suffix, "uid": str(uuid4()), "job": JOB,
            "completionTime": "2026-12-06T01:00:00Z", "conditions": [{"type": "Completed", "state": "CONDITION_" + state}],
            "template": {"serviceAccount": tool.JOB_ACCOUNT, "containers": [
                {"command": ["python"], "args": scope.args(token) + ["--release-handoff"]}]}}


class History(tool.RunHistory):
    def __init__(self, scope, old, new):
        self.credentials = None
        self.old = execution(scope, old, "old", "FAILED")
        self.new = execution(scope, new, "new", "SUCCEEDED")
        self.listed = [self.old, self.new]

    def read(self, path, params=None):
        if params is not None:
            return {"executions": self.listed} if params.get("pageToken") else {"nextPageToken": "page-two"}
        return self.old if path.endswith("-old") else self.new


class Marker:
    def __init__(self, scope, token):
        self.id = "dispatch-" + token
        self.data = {"kind": "job_handoff", "dispatchToken": token, "receiptPath": scope.uri,
                     "library": LIB.id, "batchId": scope.batch, "job": RESOURCE, "revision": tool.WEB_SERVICE + "-old",
                     "startedAt": "2026-12-06T00:30:00Z"}
        self.version = 1
        self.deleted = False

    def get(self, timeout):
        return SimpleNamespace(exists=not self.deleted, to_dict=lambda: dict(self.data), update_time=self.version)

    def delete(self, *, option, timeout):
        if option._last_update_time != self.version:
            raise FailedPrecondition("concurrent marker write")
        self.deleted = True


def test_timed_out_real_receipt_worker_and_successful_retry_only_clear_its_old_marker(monkeypatch):
    monkeypatch.setattr(tool, "pending_run_operations", lambda credentials: [])
    scope = intake()
    clock = [100.]
    cloud = OriginalsCloud(LIB)
    service = MaterialRegistrations(nullcontext, lambda *args: cloud, lambda: clock[0], for_job=True)
    monkeypatch.setattr(tool, "MaterialRegistrations", lambda **k: service)
    service.confirm_existing(LIB, OWNER, scope.batch, [cloud.source("check.pdf")])
    old = service.reserve_dispatch(LIB, OWNER, scope.batch, "received")[0]["dispatch"]["token"]
    work = lambda token, name, budget: run_registration(
        service, LIB, OWNER.digest, scope.batch, dispatch_token=token, execution=JOB + "-" + name,
        budget=budget, clock=lambda: clock[0], sleeper=lambda delay: clock.__setitem__(0, clock[0] + delay))
    marker = Marker(scope, old)
    with pytest.raises(TimeoutError):
        work(old, "old", 1)
    current = service.reserve_dispatch(LIB, OWNER, scope.batch, old)[0]["dispatch"]["token"]
    assert old != current
    cloud.search_hits.add("check.pdf")
    assert work(current, "new", 500)["state"] == "completed"
    history = History(scope, old, current)
    read = lambda scope: tool.read_closed(scope, nullcontext)
    generation, retained = read(scope)
    assert retained["execution"] == JOB + "-new" and retained["token"] == current
    for apply, state in ((False, "verified"), (True, "cleared"), (True, "absent")):
        result = tool.reconcile(marker, scope, old, read, history, apply=apply)
        assert result["state"] == state
        if state != "absent":
            assert result["receiptGeneration"] == generation
        assert marker.deleted == apply
    assert len(cloud.ops) == 1


@pytest.mark.parametrize("issue", ["missing", "active", "wrong_owner", "wrong_library", "wrong_job", "wrong_marker",
    "retry_marker", "retry_failed", "same_token", "pending_launch", "ambiguous", "receipt_race", "marker_race",
    "wrong_account", "wrong_parent", "running_tasks", "replaced_execution"])
def test_missing_or_conflicting_evidence_preserves_fence(monkeypatch, issue):
    scope, old, new = intake(), str(uuid4()), str(uuid4())
    history = History(scope, old, new)
    marker = Marker(scope, old)
    dispatch = {"state":"running", "token": new, "execution": JOB + "-new"}
    monkeypatch.setattr(tool, "pending_run_operations", lambda _:
                        [{"name": tool.PARENT + "/operations/active"}] if issue == "pending_launch" else [])
    if issue == "missing":
        history.listed = [history.new]
    if issue == "active":
        del history.old["completionTime"]
    if issue in ("wrong_owner", "wrong_library"):
        argument = "--owner" if issue == "wrong_owner" else "--library"
        args = history.old["template"]["containers"][0]["args"]
        args[args.index(argument) + 1] = "other"
    if issue == "wrong_account":
        history.old["template"]["serviceAccount"] = "other"
    if issue == "wrong_parent":
        history.new["job"] = "another-job"
    if issue == "running_tasks":
        history.old["runningCount"] = 1
    if issue == "replaced_execution":
        history.old = dict(history.old, uid=str(uuid4()))
    if issue == "wrong_job":
        marker.data["job"] = RESOURCE + "-wrong"
    if issue == "wrong_marker":
        marker.data["receiptPath"] = intake().uri
    if issue == "retry_marker":
        marker.data["dispatchToken"] = new
    if issue == "retry_failed":
        history.new["conditions"][0]["state"] = "CONDITION_FAILED"
    if issue == "same_token":
        dispatch["token"] = old
    if issue == "ambiguous":
        history.listed.append(deepcopy(history.old))
    reads = [0]
    def receipt(scope):
        reads[0] += 1
        if reads[0] == 2 and issue == "marker_race":
            marker.version += 1
        return str(reads[0] if issue == "receipt_race" else 1), dispatch
    with pytest.raises((tool.CannotClear, FailedPrecondition)):
        tool.reconcile(marker, scope, old, receipt, history, apply=True)
    assert not marker.deleted


@pytest.mark.parametrize("change", ["", "missing", "ambiguous", "binding", "no_dispatch"])
def test_preupgrade_receipt_uses_only_uniquely_adjacent_bound_gcs_version(change):
    proof = {"state":"running", "token":str(uuid4()), "updated":1, "execution":JOB + "-new"}
    prior = {"binding": "selected" if change != "binding" else "other", "dispatch": proof if change != "no_dispatch" else None}
    old = {"name":"object", "generation":"10", "timeDeleted":"instant"}
    rows = [old] * (2 if change == "ambiguous" else 0 if change == "missing" else 1)
    def get(url, *, params, timeout):
        if "versions" in params:
            assert params["prefix"] == "object"
            data = {"items":rows}
        else:
            assert params == {"alt":"media", "generation":"10"}
            data = prior
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: data)
    storage = SimpleNamespace(metadata=lambda *a, **k: {"timeCreated":"upload-start", "timeFinalized":"instant"}, root="list",
                              http=SimpleNamespace(get=get), object_url=lambda path:path)
    if change:
        with pytest.raises(tool.CannotClear):
            tool.receipt_dispatch(storage, "object", {"binding":"selected"}, "20")
    else:
        assert tool.receipt_dispatch(storage, "object", {"binding":"selected"}, "20") == proof


def test_concurrent_successful_reconciliation_is_idempotent(monkeypatch):
    monkeypatch.setattr(tool, "pending_run_operations", lambda _: [])
    scope, old, new = intake(), str(uuid4()), str(uuid4())
    marker = Marker(scope, old)
    def already_removed(**kwargs):
        marker.deleted = True
        raise FailedPrecondition("the other operator has already removed this version")
    marker.delete = already_removed
    def receipt(_):
        return "9", {"state": "running", "token": new, "execution": JOB + "-new"}
    assert tool.reconcile(marker, scope, old, receipt, History(scope, old, new), apply=True) == {"state":"absent"}


def test_old_writer_carrying_winning_token_to_another_outcome_is_not_proof():
    from app.services.material_dispatch import retain_terminal_dispatch
    launch = {"state": "running", "token":str(uuid4()), "execution": JOB+"-new", "updated": 12}
    record = {"binding":"approved", "files":[{"stage":"completed"}], "dispatch":launch}
    retain_terminal_dispatch(record, "completed")
    assert tool.receipt_dispatch(None, "object", record, "7")["token"] == launch["token"]
    record["files"][0]["stage"] = "restored"
    storage = SimpleNamespace(metadata=lambda *args, **kwargs: None)
    with pytest.raises(tool.CannotClear, match="Legacy receipt"):
        tool.receipt_dispatch(storage, "object", record, "9")
