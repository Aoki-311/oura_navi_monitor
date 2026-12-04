from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from copy import deepcopy
from uuid import uuid4

import pytest
from requests import ConnectionError

from app.domain.rag_versions import VersionConflict
from app.repositories.material_catalog import CATALOG
from app.repositories.material_registration import ImportRejected
from app.repositories.material_mutations import OriginalChanged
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
            raise OriginalChanged("旧版の内容が変わりました。")
        self.calls.append(("freeze", i))
        f = {"old": old, "scope": [base, operation, file_id], "replacement": bool(uploaded)}
        if uploaded:
            f.update(metadataReview={"digest":"abcd", "groups":[]}, staged=uploaded, oldDigest="old-content",
                     newRow={"id":"new-"+i})
        return f

    def assert_bound(self, snapshot, old, uploaded, base, operation, file_id):
        if snapshot["old"] != old or snapshot["scope"] != [base, operation, file_id]:
            raise VersionConflict("scope mismatch")

    def _old_document(self, old):
        return old if old["docId"] in self.docs else None

    def check_before_promotion(self, f):
        if self.origins[f["old"]["docId"]] != f["old"]:
            raise OriginalChanged("旧版が変わりました。")

    def reselect(self, old, frozen=None):
        return self.origins[old["docId"]].copy()

    def retained_visible(self, old):
        return self.reselect(old) == old and old["docId"] in self.docs

    def restore_source(self, f):
        restored = self.reselect(f["old"])
        return restored, restored != f["old"]

    def remove_candidate(self, f, restored, preserved):
        self.visible.discard(restored["docId"])
        return True

    def restoration_visible(self, f, restored, preserved):
        return restored["docId"] in self.docs and restored["docId"] not in self.visible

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
        self.check_before_promotion(f)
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

    def retained_after_delete(self, f):
        return self.old_absent(f) and (not f["replacement"] or f["old"]["docId"] in self.visible)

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
        for row in status["files"]:
            if row["status"] == "reviewing_metadata":
                status, _ = svc.confirm_metadata(LIB, actor, plan.operationId, row["fileId"], row["metadataReview"]["digest"])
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

def test_changed_source_can_be_reselected_in_original_receipt_and_requires_fresh_consent():
    service, cloud, plan, _ = setup()
    operation, item = plan.operationId, str(plan.items[0].fileId)
    review = service.advance(LIB, ACTOR, operation)["files"][0]
    stale = review["metadataReview"]["digest"]
    cloud.origins["old-a"] = {**cloud.origins["old-a"], "generation":"456"}
    conflict, changed = service.confirm_metadata(LIB, ACTOR, operation, item, stale)
    row = conflict["files"][0]
    assert not changed and "reselect" in row["recoveryActions"] and "old-a" in cloud.docs
    service.recover(LIB, ACTOR, operation, item, action="reselect", token=row["recoveryToken"])
    next_review = service.advance(LIB, ACTOR, operation)["files"][0]
    assert next_review["metadataReview"]["digest"] != stale
    with pytest.raises(UploadIssue):
        service.confirm_metadata(LIB, ACTOR, operation, item, stale)
    assert service.advance(LIB, ACTOR, operation)["state"] == "reviewing_metadata"
    assert ("promote", "old-a") not in cloud.calls
    new_token = next_review["metadataReview"]["digest"]
    service.confirm_metadata(LIB, ACTOR, operation, item, new_token)
    cloud.visible.add("old-a")
    assert step(service, plan, 8)["state"] == "completed"


def test_rejected_upload_can_restore_and_attach_a_corrected_file_to_same_receipt():
    svc, cloud, plan, _ = setup()
    operation, item = plan.operationId, str(plan.items[0].fileId)
    cloud.failure = ("import", "operation-old-a")
    row = step(svc, plan, 4)["files"][0]
    assert row["recoveryActions"] == ["restore"]
    args = dict(action="restore", token=row["recoveryToken"])
    assert svc.recover(LIB, ACTOR, operation, item, **args)[1] is True
    assert svc.recover(LIB, ACTOR, operation, item, **args)[1] is False
    restored = step(svc, plan, 3)
    assert restored["state"] == "restored" and restored["files"][0]["recoveryActions"] == ["correct", "reselect"]
    correction = inputs(cloud)
    args = dict(action="correct", token=restored["files"][0]["recoveryToken"], batch_id=correction.batchId,
                upload_file_id=correction.items[0].fileId)
    assert svc.recover(LIB, ACTOR, operation, item, **args)[1] is True
    assert svc.recover(LIB, ACTOR, operation, item, **args)[1] is False
    with pytest.raises(UploadIssue):
        svc.create(LIB, ACTOR, correction)
    revised = svc.advance(LIB, ACTOR, operation)
    assert revised["state"] == "reviewing_metadata" and revised["files"][0]["fileId"] == item
    svc.confirm_metadata(LIB, ACTOR, operation, item, revised["files"][0]["metadataReview"]["digest"])
    cloud.visible.add("old-a")
    assert step(svc, plan, 8)["state"] == "completed"


def test_changed_delete_is_cancelled_and_frees_reservations_even_with_mixed_failures():
    svc, cloud, plan, _ = setup("delete", ("stale", "retry", "complete"))
    step(svc, plan, 3)
    cloud.origins["stale"] = {**cloud.origins["stale"], "generation": "777"}
    cloud.failure = ("delete", "retry")
    state = step(svc, plan, 9)
    assert state["retryable"] and state["completedCount"] == 1
    original = state["files"][0]
    after, retried = svc.retry_once(LIB, ACTOR, plan.operationId)
    assert retried and after["files"][0] == original
    assert step(svc, plan, 9)["retryable"] is False
    assert cloud.docs == {"stale"}
    assert original["recoveryActions"] == ["restore"]
    svc.recover(LIB, ACTOR, plan.operationId, original["fileId"], action="restore", token=original["recoveryToken"])
    restored = step(svc, plan, 2)
    assert restored["state"] == "restored" and restored["completedCount"] == 2
    assert restored["files"][0]["currentOld"]["generation"] == "777"
    assert cloud.docs == {"stale"} and cloud.calls.count(("actually_deleted", "complete")) == 1

    from app.services.material_mutations import locked_resources
    row = {"old": restored["files"][0]["currentOld"]}
    assert all(cloud.storage.receipt(key)[0] == {"available": True} for key in locked_resources(LIB, row))


def test_unapproved_legacy_receipt_cannot_remove_old_version_or_cancel_uncertain_import():
    svc, cloud, plan, clock = setup()
    step(svc, plan, 2)
    record, version = svc.required(cloud, LIB, ACTOR, plan.operationId)
    row = record["files"][0]
    del row["frozen"]["metadataReview"]
    row.pop("approved")
    row.update(stage="submitting", uncertain=True)
    svc.write(cloud, paths(LIB, ACTOR), record, version)
    cloud.visible.add("old-a")
    assert svc.advance(LIB, ACTOR, plan.operationId)["state"] == "running"
    clock[0] += OBSERVATION_SECONDS + 1
    status = svc.advance(LIB, ACTOR, plan.operationId)
    assert "recoveryActions" not in status["files"][0] and "old-a" in cloud.docs
    record, version = svc.required(cloud, LIB, ACTOR, plan.operationId)
    row = record["files"][0]
    row.pop("error")
    row.pop("uncertain")
    row["stage"] = "removing_old_document"
    svc.write(cloud, paths(LIB, ACTOR), record, version)
    status = svc.advance(LIB, ACTOR, plan.operationId)
    assert not status["retryable"] and status["files"][0]["recoveryActions"] == ["restore"]
    assert cloud.docs == {"old-a"} and ("actually_deleted", "old-a") not in cloud.calls


def test_restored_receipt_can_refresh_current_original_after_another_external_write():
    svc, cloud, plan, _ = setup()
    op, file_id = plan.operationId, str(plan.items[0].fileId)
    row = svc.advance(LIB, ACTOR, op)["files"][0]
    svc.recover(LIB, ACTOR, op, file_id, action="restore", token=row["recoveryToken"])
    restored = step(svc, plan, 4)["files"][0]
    cloud.origins["old-a"] = {**cloud.origins["old-a"], "generation": "999"}
    state, dispatch = svc.recover(LIB, ACTOR, op, file_id, action="reselect", token=restored["recoveryToken"])
    assert not dispatch and state["files"][0]["currentOld"]["generation"] == "999"
    assert state["state"] == "restored" and svc.advance(LIB, ACTOR, op) == state
    assert "old-a" in cloud.docs and ("promote", "old-a") not in cloud.calls


def test_retain_after_old_id_is_gone_waits_for_old_hit_and_releases_batch():
    svc, cloud, plan, _ = setup("delete")
    state = step(svc, plan, 2)
    assert state["files"][0]["stage"] == "removing_old_source" and not cloud.docs
    cloud.origins["old-a"] = {**cloud.origins["old-a"], "generation": "999"}
    def refuse_remove(f):
        raise OriginalChanged("別の原本が保存されています。")
    cloud.remove_old_source = refuse_remove
    state = step(svc, plan)
    row = state["files"][0]
    assert row["recoveryActions"] == ["retain"] and not state["retryable"]
    cloud.old_hits.add("old-a")
    svc.recover(LIB, ACTOR, plan.operationId, row["fileId"], action="retain", token=row["recoveryToken"])
    assert step(svc, plan)["state"] == "running"
    cloud.old_hits.clear()
    done = step(svc, plan)
    assert done["state"] == "completed" and done["files"][0]["keptConcurrentSource"]
    assert cloud.origins["old-a"]["generation"] == "999"
