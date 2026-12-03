from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from copy import deepcopy
from uuid import uuid4

import pytest
from requests import ConnectionError

from app.domain.rag_versions import VersionConflict
from app.repositories.material_catalog import CATALOG
from app.repositories.material_registration import ImportRejected
from app.services.material_mutations import MaterialMutations, MutationPlan, OBSERVATION_SECONDS
from app.services.material_upload_batches import UploadIssue, UploadPlan, claim_workflow, object_path, paths, prepare
from test_material_registrations import Store


LIB = CATALOG["misw-product-base_1795660923957"]
ACTOR = "operator@example.invalid"


class Cloud:
    def __init__(self):
        self.storage = Store()
        self.origins = {}
        self.visible = set()
        self.old_hits = set()
        self.docs = set()
        self.calls = []
        self.failure = None
        self.pending_import = False

    def freeze(self, old, uploaded, base, operation, file_id):
        i = old["docId"]
        if self.origins.get(i) != old or i not in self.docs:
            raise VersionConflict("旧版の内容が変わりました。")
        self.calls.append(("freeze", i))
        return {"old": old, "scope": [base, operation, file_id], "replacement": bool(uploaded)}

    def assert_bound(self, snapshot, old, uploaded, base, operation, file_id):
        if snapshot != {"old": old, "scope": [base, operation, file_id], "replacement": bool(uploaded)}:
            raise VersionConflict("scope mismatch")

    def promote(self, f):
        self.calls.append(("promote", f["old"]["docId"]))

    def submit(self, f):
        i = f["old"]["docId"]
        self.calls.append(("submit", i))
        if self.failure == ("submit", i):
            self.failure = None
            raise ConnectionError()
        return "operation-" + i

    def operation(self, op):
        if self.failure == ("import", op):
            self.failure = None
            raise ImportRejected()
        return "pending" if self.pending_import else "done"

    def new_visible(self, f):
        return f["old"]["docId"] in self.visible

    def remove_old_doc(self, f):
        i = f["old"]["docId"]
        self.calls.append(("delete", i))
        if self.failure == ("delete", i):
            self.failure = None
            raise ConnectionError()
        if i in self.docs:
            self.docs.remove(i)
            self.calls.append(("actually_deleted", i))
        if self.failure == ("after_delete", i):
            self.failure = None
            raise ConnectionError()

    def remove_old_source(self, f):
        i = f["old"]["docId"]
        self.calls.append(("source", i))
        if not f["replacement"]:
            self.origins.pop(i, None)

    def old_absent(self, f):
        i = f["old"]["docId"]
        return i not in self.docs and i not in self.old_hits


def inputs(cloud, action="replace", ids=("old-a",), actor=ACTOR):
    op = str(uuid4())
    items = []
    for i in ids:
        old = dict(path=LIB.folder + "/" + i + ".pdf", docId=i, generation="123")
        if i not in cloud.origins:
            cloud.origins[i] = old
            cloud.docs.add(i)
        items.append(dict(fileId=str(uuid4()), old=old))
    body = dict(operationId=op, action=action, confirmed=True, items=items)
    if action == "replace":
        body["batchId"] = op
        plan = UploadPlan.model_validate(dict(batchId=op, mode="replace", prefix=LIB.folder,
                            files=[{**r, "relativePath":r["old"]["path"].split("/")[-1], "size":10, "sha256":"d"*64}
                                   for r in items]))
        batch = prepare(LIB, plan)
        base = paths(LIB, actor)
        batch.update(_owner=base.rsplit("/",1)[1], state="awaiting_confirmation")
        for row in batch["files"]:
            row.update(status="uploaded", generation="222", uri=f"gs://{LIB.bucket}/" + object_path(LIB, actor, op, row))
        cloud.storage.save_receipt(f"{base}/batches/{op}.json", batch, "0", {})
    return MutationPlan.model_validate(body)


def setup(action="replace", ids=("old-a",)):
    c, clock = Cloud(), [10]
    service = MaterialMutations(lambda:nullcontext(None), lambda *_:c, lambda:clock[0])
    plan = inputs(c, action, ids)
    got, created = service.create(LIB, ACTOR, plan)
    assert created and got["state"] == "running"
    return service, c, plan, clock


def step(svc, plan, count=1, actor=ACTOR):
    for _ in range(count):
        status = svc.advance(LIB, actor, plan.operationId)
    return status


def test_new_search_then_old_absence_are_both_required_and_rechecked():
    service, cloud, plan, _ = setup()
    cloud.old_hits.add("old-a")
    step(service,plan,8)
    assert cloud.calls.count(("submit","old-a")) == 1 and "old-a" in cloud.docs
    cloud.visible.add("old-a")
    assert step(service,plan)["files"][0]["stage"] == "removing_old_document"
    cloud.visible.clear()
    step(service,plan)
    assert "old-a" in cloud.docs
    cloud.visible.add("old-a")
    result = step(service,plan,5)
    assert result["state"] == "running" and "old-a" not in cloud.docs
    cloud.old_hits.clear()
    cloud.visible.clear()
    assert step(service,plan)["state"] == "running"
    cloud.visible.add("old-a")
    assert step(service,plan)["state"] == "completed"
    assert service.create(LIB,ACTOR,plan)[1] is False
    assert cloud.calls.count(("delete","old-a")) == 1


def test_failed_file_does_not_stop_siblings_and_retries_do_not_repeat_them():
    service, cloud, plan, _ = setup("delete",("old-a","old-b"))
    cloud.failure = ("delete","old-a")
    pending = step(service,plan,3)
    assert pending["state"] == "running" and pending["failedCount"] == 1 and not pending["retryable"]
    assert service.retry_once(LIB, ACTOR, plan.operationId)[1] is False
    result = step(service,plan,6)
    assert result["state"]=="failed" and result["completedCount"]==result["failedCount"]==1
    assert "old-a" in cloud.docs and "old-b" not in cloud.docs
    assert service.retry_once(LIB,ACTOR,plan.operationId)[1] is True
    assert service.retry_once(LIB,ACTOR,plan.operationId)[1] is False
    assert step(service,plan,4)["state"]=="completed"
    assert not cloud.docs and not cloud.origins
    assert cloud.calls.count(("delete","old-b"))==1


def test_lost_import_ack_only_resubmits_after_index_observation_and_explicit_retry():
    service, cloud, plan, now = setup()
    cloud.failure=("submit","old-a")
    assert step(service,plan,3)["state"]=="running"
    step(service,plan)
    now[0] += OBSERVATION_SECONDS + 1
    assert step(service,plan)["state"]=="failed"
    assert cloud.calls.count(("submit","old-a"))==1
    service.retry_once(LIB,ACTOR,plan.operationId)
    cloud.visible.add("old-a")  # Original import arrived during manual retry.
    assert step(service,plan,5)["state"]=="completed"
    assert cloud.calls.count(("submit","old-a"))==1


def test_known_failed_import_retries_same_frozen_row_and_preserves_old_until_visible():
    service, cloud, plan, _ = setup()
    cloud.failure=("import","operation-old-a")
    assert step(service,plan,4)["state"]=="failed" and "old-a" in cloud.docs
    service.retry_once(LIB,ACTOR,plan.operationId)
    step(service,plan,2)
    assert cloud.calls.count(("submit","old-a"))==2 and cloud.calls.count(("freeze","old-a"))==1
    cloud.visible.add("old-a")
    assert step(service,plan,4)["state"]=="completed"


def test_cross_operator_overlapping_operation_is_blocked_unrelated_row_can_finish():
    service, cloud, plan, _ = setup()
    assert step(service,plan)["files"][0]["stage"]=="promoting"
    other = "another@example.invalid"
    contender = inputs(cloud, "delete", ("old-a","old-b"), other)
    service.create(LIB, other, contender)
    other_state = step(service,contender,9,other)
    assert other_state["state"]=="failed" and other_state["completedCount"]==1
    assert "old-a" in cloud.docs and "old-b" not in cloud.docs
    assert step(service,plan,3)["state"]=="running"
    cloud.visible.add("old-a")
    assert step(service,plan,5)["state"]=="completed"
    service.retry_once(LIB,other,contender.operationId)
    assert step(service,contender,1,other)["state"]=="failed"
    assert cloud.calls.count(("delete","old-a"))==1


def test_duplicate_accept_is_cas_guarded_and_existing_legacy_or_other_scope_rejected():
    svc,cloud,plan,_ = setup()
    duplicate=inputs(cloud, "delete", ("new",))
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(lambda _:svc.create(LIB,ACTOR,duplicate)[1],range(2)))==[False,True]
    with pytest.raises(UploadIssue):
        svc.get(LIB, "nobody@example.invalid", plan.operationId)
    with pytest.raises(UploadIssue):
        svc.get(CATALOG["lcs-product-base_1791122993584"], ACTOR, plan.operationId)
    with pytest.raises(UploadIssue):
        claim_workflow(cloud.storage,LIB,ACTOR,plan.operationId,"registration")
    old_flow = inputs(cloud)
    claim_workflow(cloud.storage,LIB,ACTOR,old_flow.operationId,"registration")
    with pytest.raises(UploadIssue):
        svc.create(LIB,ACTOR,old_flow)
    prev = inputs(cloud)
    cloud.storage.save_receipt(f"{paths(LIB,ACTOR)}/registrations/{prev.operationId}.json",{"state":"completed"},"0",{})
    with pytest.raises(UploadIssue):
        svc.create(LIB,ACTOR,prev)


def test_drifted_old_and_rebound_replacement_upload_never_touch_the_index():
    service, cloud, plan, _ = setup("delete")
    cloud.origins["old-a"]=dict(cloud.origins["old-a"],generation="124")
    assert step(service,plan)["state"]=="failed" and not cloud.calls
    fresh = inputs(cloud)
    bad = fresh.model_copy(deep=True)
    bad.items[0].old.generation = "999"
    with pytest.raises(UploadIssue):
        service.create(LIB,ACTOR,bad)
    altered=deepcopy(fresh.model_dump(mode="json"))
    altered["items"][0]["old"]["path"]="other_bu/a.pdf"
    with pytest.raises(UploadIssue):
        service.create(LIB,ACTOR,MutationPlan.model_validate(altered))


def test_ack_loss_after_delete_resumes_without_deleting_another_document():
    svc, cloud, plan, _ = setup("delete", ("target",))
    cloud.docs.add("untouched")
    cloud.failure = ("after_delete", "target")
    result = step(svc, plan, 2)
    assert result["state"] == "failed"
    assert cloud.docs == {"untouched"}
    svc.retry_once(LIB, ACTOR, plan.operationId)
    assert step(svc, plan, 3)["state"] == "completed"
    assert cloud.docs == {"untouched"}
    assert cloud.calls.count(("actually_deleted", "target")) == 1


def test_two_workers_merge_sibling_receipts_without_replaying_completed_rows():
    svc, cloud, plan, _ = setup("delete", ("first", "second", "third"))
    with ThreadPoolExecutor(4) as workers:
        list(workers.map(lambda _: step(svc, plan, 4), range(8)))
    result = step(svc, plan, 6)
    assert result["state"] == "completed" and result["completedCount"] == 3
    assert sorted(i for action, i in cloud.calls if action == "actually_deleted") == ["first", "second", "third"]
