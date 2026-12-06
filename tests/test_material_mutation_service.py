from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from copy import deepcopy
from threading import Barrier, Event
from types import SimpleNamespace
from uuid import uuid4

import pytest
from requests import ConnectionError

from app.domain.rag_versions import SearchObservationPending, VersionConflict, digest
from app.repositories.material_catalog import CATALOG
from app.repositories.material_registration import ImportRejected
from app.repositories.material_mutations import DeletionBlocked, IndexDeleteRejected, OriginalChanged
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
        self.gates = {}
        self.held = set()

    def deletion_inventory(self):
        return self.origins

    def deletion_approval(self, old, inventory):
        assert inventory is self.origins
        if self.origins.get(old["docId"]) != old or old["docId"] not in self.docs:
            raise OriginalChanged("対象の原本または文書IDが変更されています。")
        return digest(old)

    def freeze(self, old, uploaded, base, operation, file_id):
        i = old["docId"]
        if self.origins.get(i) != old or i not in self.docs:
            raise OriginalChanged("旧版の内容が変わりました。")
        self.calls.append(("freeze", i))
        f = {"old": old, "scope": [base, operation, file_id], "replacement": bool(uploaded)}
        if not uploaded:
            f["deleteApproval"] = digest(old)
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

    def retained_visible(self, old, cursor=None):
        return self.reselect(old) == old and old["docId"] in self.docs

    def restore_source(self, f, *, old_cursor=None):
        restored = self.reselect(f["old"])
        return restored, restored != f["old"]

    def remove_candidate(self, f, restored, preserved, *, before_delete, on_unsent, observe_only,
                         legacy_index_first, old_cursor, new_cursor):
        i = restored["docId"]
        if i in self.visible:
            if observe_only or not before_delete():
                return False
            self.calls.append(("delete_candidate", i))
            if self.failure == ("candidate_rejected", i):
                self.failure = None
                raise IndexDeleteRejected("新版の取り消しが明示的に拒否されました。")
            if self.failure == ("candidate_lost", i):
                self.failure = None
                raise ConnectionError("lost index response")
            self.visible.remove(i)
            return False
        return True

    def restoration_visible(self, f, restored, preserved, new_cursor=None, old_cursor=None):
        return restored["docId"] in self.docs and restored["docId"] not in self.visible

    def restoration_observation(self, f, restored, preserved, receipt, new_cursor=None, old_cursor=None):
        if restored != self.origins[restored["docId"]]:
            return "superseded"
        if not receipt.get("importTerminal") and self.pending_import:
            return "awaiting_restore"
        return "verified" if self.restoration_visible(f, restored, preserved) else "verifying_restoration"

    def promote(self, f):
        self.calls.append(("promote", f["old"]["docId"]))
        return "333"

    def candidate_present(self, row):
        return row["id"].removeprefix("new-") in self.visible

    def prepare_submission(self, f, token):
        self.calls.append(("prepare", token))
        self.gates[token] = "ready"

    def dispatch_ready(self, f, token):
        return self.gates.get(token) == "ready"

    def prepare_inputs(self, f, token):
        self.calls.append(("prepare_inputs", token))

    def protect_inputs(self, f, token):
        self.held.add(token)

    def release_inputs(self, f, token):
        self.held.discard(token)

    def import_quiescent(self):
        return not self.pending_import

    def untracked_restore_safe(self, frozen):
        return not self.pending_import

    def previous_submission(self, f, entry, *, read_only=False):
        if not entry.get("operation") and (not entry.get("attemptToken") or f["old"]["docId"] not in self.visible):
            return "unknown", None
        op = entry.get("operation") or "operation-" + f["old"]["docId"]
        if self.failure == ("import", op):
            return "failed", None
        return ("pending" if self.pending_import else "succeeded"), None

    def parsed_failure(self, f, diagnostic=None, *, read_only=False):
        return ""

    def submit(self, f, token):
        i = f["old"]["docId"]
        assert self.gates[token] == "ready"
        self.gates[token] = "sending"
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

    def new_visible(self, f, cursor=None):
        return f["old"]["docId"] in self.visible

    def completed_observation(self, entry, snapshot):
        return {"registrationStatus": "registered" if self.new_visible(entry["frozen"]) else "waiting"}

    def _delete_id(self, i):
        self.calls.append(("delete", i))
        if self.failure == ("delete", i):
            self.failure = None
            raise IndexDeleteRejected("明示的に拒否されました。")
        if i in self.docs:
            self.docs.remove(i)
            self.calls.append(("actually_deleted", i))
        if self.failure == ("after_delete", i):
            self.failure = None
            raise ConnectionError()

    def delete_approved_source(self, f, *, legacy_index_first=False, require_index_absent=False, successor_cursor=None):
        i = f["old"]["docId"]
        current = self.origins.get(i)
        if current and current != f["old"]:
            raise OriginalChanged("原本が更新されています。")
        if i not in self.docs and not legacy_index_first:
            raise VersionConflict("文書IDがありません。")
        if require_index_absent and i in self.docs:
            return False
        if f["replacement"] and not self.new_visible(f, successor_cursor):
            raise SearchObservationPending("新版を確認できません。")
        if current and (not f["replacement"] or f["staged"]["targetPath"] != f["old"]["path"]):
            self.calls.append(("source", i))
            self.origins.pop(i)

    def delete_document_after_source(self, f, *, before_delete, on_unsent, successor_cursor=None):
        i = f["old"]["docId"]
        if f["replacement"] and f["staged"]["targetPath"] == f["old"]["path"]:
            self.check_before_promotion(f)
        elif self.origins.get(i):
            raise OriginalChanged("原本が更新されています。")
        if f["replacement"] and not self.new_visible(f, successor_cursor):
            raise VersionConflict("新版を確認できません。")
        if i in self.docs and before_delete():
            self._delete_id(i)

    def delete_observation(self, entry, cursor=None):
        return None

    def retained_after_delete(self, f, new_cursor=None, old_cursor=None):
        return self.old_absent(f) and (not f["replacement"] or f["old"]["docId"] in self.visible)

    def old_absent(self, f, cursor=None):
        i = f["old"]["docId"]
        return i not in self.docs and i not in self.old_hits


def inputs(cloud, action="replace", ids=("old-a",), actor=ACTOR, *, rename=False):
    op = str(uuid4())
    items = []
    for i in ids:
        old = dict(path=LIB.folder + "/" + i + ".pdf", docId=i, generation="123")
        if i not in cloud.origins:
            cloud.origins[i] = old
            cloud.docs.add(i)
        item = dict(fileId=str(uuid4()), old=old)
        if action == "delete":
            item["deleteSelection"] = digest(old)
        items.append(item)
    body = dict(operationId=op, action=action, confirmed=True, items=items)
    if action == "replace":
        body["batchId"] = op
        plan = UploadPlan.model_validate(dict(batchId=op, mode="replace", prefix=LIB.folder,
                            files=[{**r, "relativePath": ("new-" if rename else "") + r["old"]["path"].split("/")[-1], "size":10, "sha256":"d"*64}
                                   for r in items]))
        batch = prepare(LIB, plan)
        base = paths(LIB, actor)
        batch.update(_owner=base.rsplit("/",1)[1], state="awaiting_confirmation")
        for row in batch["files"]:
            row.update(status="uploaded", generation="222", uri=f"gs://{LIB.bucket}/" + object_path(LIB, actor, op, row))
        cloud.storage.save_receipt(f"{base}/batches/{op}.json", batch, "0", {})
    return MutationPlan.model_validate(body)


def setup(action="replace", ids=("old-a",), *, rename=False):
    c, clock = Cloud(), [10]
    service = MaterialMutations(lambda:nullcontext(None), lambda *_:c, lambda:clock[0])
    plan = inputs(c, action, ids, rename=rename)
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
    assert step(service,plan)["files"][0]["stage"] == "deleting_source"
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


def test_completed_request_rechecks_current_search_without_reopening_its_work():
    svc, cloud, plan, _ = setup()
    step(svc, plan, 4)
    cloud.visible.add("old-a")
    assert step(svc, plan, 5)["state"] == "completed"
    cloud.visible.clear()
    view = svc.get(LIB, ACTOR, plan.operationId)
    assert view["state"] == "running" and view["observationOnly"] and "dispatch" not in view
    assert view["files"][0]["stage"] == "verifying_new" and view["completedCount"] == 0
    assert svc.required(cloud, LIB, ACTOR, plan.operationId)[0]["files"][0]["stage"] == "completed"
    assert svc.advance(LIB, ACTOR, plan.operationId)["state"] == "completed"
    cloud.visible.add("old-a")
    assert svc.get(LIB, ACTOR, plan.operationId)["state"] == "completed"
    cloud.completed_observation = lambda entry, snapshot: None
    cloud.visible.clear()
    unknown = svc.get(LIB, ACTOR, plan.operationId)
    assert unknown["state"] == "failed" and unknown["files"][0]["errorKind"] == "identity_conflict"
    successor = str(uuid4())
    cloud.completed_observation = lambda entry, snapshot: {"registrationStatus": "superseded", "supersededBy": successor}
    history = svc.get(LIB, ACTOR, plan.operationId)
    assert history["state"] == "completed" and history["files"][0]["supersededBy"] == successor
    assert cloud.calls.count(("submit", "old-a")) == 1


def test_failed_file_does_not_stop_siblings_and_retries_do_not_repeat_them():
    service, cloud, plan, _ = setup("delete",("old-a","old-b"))
    cloud.failure = ("delete","old-a")
    pending = step(service,plan,5)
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


@pytest.mark.parametrize("selection", [None, "0" * 64])
def test_new_delete_requires_exact_selection_but_reopen_retains_its_original_identity(selection):
    cloud = Cloud()
    service = MaterialMutations(nullcontext, lambda *_: cloud)
    plan = inputs(cloud, "delete", ("blocked", "good"))
    plan.items[0].deleteSelection = selection
    receipt, dispatch = service.create(LIB, ACTOR, plan)
    assert dispatch and receipt["files"][0]["errorKind"] == "delete_blocked"
    assert service.create(LIB, ACTOR, plan)[1] is False
    assert step(service, plan, 6)["completedCount"] == 1
    assert cloud.origins.keys() == cloud.docs == {"blocked"}
    assert ("actually_deleted", "blocked") not in cloud.calls


def test_lost_import_ack_never_resubmits_even_after_delayed_observation_and_retry():
    service, cloud, plan, now = setup()
    cloud.failure=("submit","old-a")
    cloud.previous_submission = lambda f, entry, read_only=False: ("unknown", None)
    assert step(service,plan,3)["state"]=="running"
    step(service,plan)
    now[0] += OBSERVATION_SECONDS + 1
    pending = step(service, plan)
    assert pending["state"] == "failed"
    assert pending["files"][0]["errorKind"] == "manual_confirmation_required"
    assert cloud.calls.count(("submit","old-a"))==1
    assert service.retry_once(LIB,ACTOR,plan.operationId)[1] is True
    cloud.visible.add("old-a")  # Original import arrived during manual retry.
    assert step(service,plan,6)["state"]=="completed"
    assert cloud.calls.count(("submit","old-a"))==1


def test_known_failed_import_retries_same_frozen_row_and_preserves_old_until_visible():
    service, cloud, plan, _ = setup()
    cloud.failure=("import","operation-old-a")
    assert step(service,plan,4)["state"]=="failed" and "old-a" in cloud.docs
    cloud.failure = None
    service.retry_once(LIB,ACTOR,plan.operationId)
    step(service,plan,2)
    assert cloud.calls.count(("submit","old-a"))==2 and cloud.calls.count(("freeze","old-a"))==1
    cloud.visible.add("old-a")
    assert step(service,plan,4)["state"]=="completed"


def test_lost_ack_and_terminal_pdf_parse_failure_visible_before_worker_saves_and_never_resent():
    from app.domain.rag_diagnostics import parse_failure_guidance
    svc, cloud, plan, clock = setup()
    cloud.failure = ("submit", "old-a")
    assert step(svc, plan, 3)["state"] == "running"
    record, _ = svc.required(cloud, LIB, ACTOR, plan.operationId)
    token = record["files"][0]["attemptToken"]
    assert cloud.calls.count(("prepare", token)) == 1
    diagnostic = {"parseFailure": True}
    cloud.previous_submission = lambda f, entry, read_only=False: ("failed", diagnostic)
    cloud.parsed_failure = lambda f, diagnostic=None, read_only=False: (
        parse_failure_guidance("application/pdf") if diagnostic else "")
    seen = svc.get(LIB, ACTOR, plan.operationId)
    assert seen["state"] == "failed" and not seen["retryable"]
    row = seen["files"][0]
    assert row["errorKind"] == "parse_failure" and "暗号化" in row["error"] and row["recoveryActions"] == ["restore"]
    assert svc.required(cloud, LIB, ACTOR, plan.operationId)[0]["files"][0].get("error") is None
    seen = svc.advance(LIB, ACTOR, plan.operationId)
    assert seen["files"][0]["error"] == row["error"]
    clock[0] += 2 * OBSERVATION_SECONDS
    assert svc.retry_once(LIB, ACTOR, plan.operationId)[1] is False
    assert cloud.calls.count(("submit", "old-a")) == 1 and "old-a" in cloud.docs


@pytest.mark.parametrize("confirm_before_ack", [True, False])
def test_projected_pdf_failure_accepts_restore_while_import_worker_is_saving(confirm_before_ack):
    service, cloud, plan, _ = setup()
    step(service, plan, 2)
    accepted, return_ack = Event(), Event()
    submit = cloud.submit

    def delay_ack(frozen, token):
        operation = submit(frozen, token)
        accepted.set()
        assert return_ack.wait(20)
        return operation

    cloud.submit = delay_ack
    cloud.pending_import = True
    cloud.parsed_failure = lambda *args, **kwargs: "PDF の解析に失敗しました。" if accepted.is_set() else ""
    with ThreadPoolExecutor(max_workers=1) as pool:
        in_flight = pool.submit(service.advance, LIB, ACTOR, plan.operationId)
        try:
            assert accepted.wait(20)
            row = service.get(LIB, ACTOR, plan.operationId)["files"][0]
            assert row["errorKind"] == "parse_failure" and row["recoveryActions"] == ["restore"]
            if not confirm_before_ack:
                return_ack.set()
                in_flight.result(timeout=20)
            args = dict(action="restore", token=row["recoveryToken"])
            response, changed = service.recover(LIB, ACTOR, plan.operationId, row["fileId"], **args)
            assert changed and response["files"][0]["stage"] == "awaiting_restore"
            assert not service.recover(LIB, ACTOR, plan.operationId, row["fileId"], **args)[1]
        finally:
            return_ack.set()
            in_flight.result(timeout=20)

    saved = service.required(cloud, LIB, ACTOR, plan.operationId)[0]["files"][0]
    assert saved["stage"] == "awaiting_restore" and saved["operation"] == "operation-old-a"
    assert step(service, plan, 2)["files"][0]["stage"] == "awaiting_restore"
    cloud.pending_import = False
    assert step(service, plan, 4)["state"] == "restored"
    assert cloud.calls.count(("submit", "old-a")) == 1 and cloud.docs == {"old-a"}


def test_pending_search_preserves_continuation_on_restart_and_never_authorizes_early_removal():
    svc, cloud, plan, clock = setup()
    step(svc, plan, 4)
    def delayed(frozen, cursor=None):
        if not cursor.get("nextPage"):
            cursor["nextPage"] = "second"
            raise SearchObservationPending(SearchObservationPending.TIME_LIMIT)
        return frozen["old"]["docId"] in cloud.visible
    cloud.new_visible = delayed
    assert step(svc, plan)["files"][0]["stage"] == "verifying_new"
    clock[0] += 2 * OBSERVATION_SECONDS
    svc = MaterialMutations(lambda: nullcontext(None), lambda *_: cloud, lambda: clock[0])
    assert svc.required(cloud, LIB, ACTOR, plan.operationId)[0]["files"][0]["newSearchCursor"] == {"nextPage": "second"}
    assert step(svc, plan)["state"] == "running" and "old-a" in cloud.docs
    cloud.visible.add("old-a")
    assert step(svc, plan, 5)["state"] == "completed"
    assert cloud.calls.count(("submit", "old-a")) == 1


@pytest.mark.parametrize("operation_missing", [True, False])
def test_restore_waits_for_late_import_even_when_external_generation_has_replaced_source(operation_missing):
    svc, cloud, plan, _ = setup()
    cloud.pending_import = True
    step(svc, plan, 3)
    cloud.origins["old-a"] = {**cloud.origins["old-a"], "generation": "984"}
    def external_source_changed(*args, **kwargs):
        raise OriginalChanged("原本が変更されました。")
    cloud.parsed_failure = external_source_changed
    if operation_missing:
        cloud.previous_submission = lambda *args, **kwargs: ("unknown", None)
    row = step(svc, plan)["files"][0]
    assert row["errorKind"] == "original_changed"
    receipt, _ = svc.recover(LIB, ACTOR, plan.operationId, row["fileId"], action="restore", token=row["recoveryToken"])
    assert receipt["files"][0]["stage"] == "awaiting_restore"
    assert step(svc, plan, 4)["files"][0]["stage"] == "awaiting_restore"
    cloud.visible.add("old-a")
    assert step(svc, plan)["files"][0]["stage"] == "awaiting_restore"
    assert cloud.held and cloud.visible and cloud.docs == {"old-a"}
    cloud.pending_import = False
    done = step(svc, plan, 5)
    assert done["state"] == "restored" and done["files"][0]["currentOld"]["generation"] == "984"
    assert cloud.calls.count(("submit", "old-a")) == 1
    assert not cloud.held and not cloud.visible and cloud.docs == {"old-a"}


def test_archived_restoration_waits_for_late_import_and_resumes_from_pinned_restored_generation():
    svc, cloud, plan, _ = setup()
    step(svc, plan, 3)
    record, version = svc.required(cloud, LIB, ACTOR, plan.operationId)
    row = record["files"][0]
    row.update(stage="restored", restoredOld=row["old"], keptCurrentOriginal=False, candidateCleanupVersion=1)
    row.pop("holdingSources")
    svc.write(cloud, paths(LIB, ACTOR), record, version)
    cloud.pending_import = True
    view = svc.get(LIB, ACTOR, plan.operationId)
    assert view["files"][0]["stage"] == "awaiting_restore" and view["restoredCount"] == 0
    assert svc.required(cloud, LIB, ACTOR, plan.operationId)[0]["files"][0]["stage"] == "restored"
    cloud.visible.add("old-a")
    cloud.pending_import = False
    view = svc.get(LIB, ACTOR, plan.operationId)
    assert view["files"][0]["stage"] == "verifying_restoration" and view["files"][0]["recoveryActions"] == ["restore"]
    svc.recover(LIB, ACTOR, plan.operationId, row["fileId"], action="restore", token=view["files"][0]["recoveryToken"])
    assert step(svc, plan)["files"][0]["stage"] == "removing_candidate"
    assert step(svc, plan, 3)["state"] == "restored"
    final = svc.required(cloud, LIB, ACTOR, plan.operationId)[0]["files"][0]
    assert final["importTerminal"] and final["restoredOld"] == row["old"]
    assert cloud.docs == {"old-a"} and not cloud.visible and cloud.calls.count(("submit", "old-a")) == 1


def start_candidate_cleanup(*, rename=False):
    svc, cloud, plan, clock = setup(rename=rename)
    cloud.failure = ("import", "operation-old-a")
    row = step(svc, plan, 4)["files"][0]
    request = dict(action="restore", token=row["recoveryToken"])
    assert svc.recover(LIB, ACTOR, plan.operationId, row["fileId"], **request)[1]
    cloud.visible.add("old-a")
    for _ in range(3):
        if step(svc, plan)["files"][0]["stage"] == "removing_candidate":
            break
    row = svc.required(cloud, LIB, ACTOR, plan.operationId)[0]["files"][0]
    assert row["stage"] == "removing_candidate" and row["candidateCleanupVersion"] == 1
    assert "candidateDeleteDispatchToken" not in row
    return svc, cloud, plan, clock, request


@pytest.mark.parametrize("rename", [False, True])
def test_candidate_ack_loss_waits_through_retry_duplicate_restore_and_late_reappearance(rename):
    svc, cloud, plan, clock, request = start_candidate_cleanup(rename=rename)
    item = str(plan.items[0].fileId)
    cloud.failure = ("candidate_lost", "old-a")
    assert step(svc, plan, 3)["state"] == "running"
    record, _ = svc.required(cloud, LIB, ACTOR, plan.operationId)
    token = record["files"][0]["candidateDeleteDispatchToken"]
    assert not svc.recover(LIB, ACTOR, plan.operationId, item, **request)[1]
    clock[0] += OBSERVATION_SECONDS + 1
    assert step(svc, plan)["state"] == "failed" and svc.retry_once(LIB, ACTOR, plan.operationId)[1]
    assert step(svc, plan, 2)["state"] == "running"
    cloud.visible.clear()
    assert step(svc, plan, 2)["state"] == "restored"
    cloud.visible.add("old-a")
    reopened, dispatch = svc.recover(LIB, ACTOR, plan.operationId, item, **request)
    assert not dispatch and reopened["state"] != "restored"
    from app.services.material_mutations import recovery_token
    record, _ = svc.required(cloud, LIB, ACTOR, plan.operationId)
    assert record["files"][0]["candidateDeleteDispatchToken"] == token
    with pytest.raises(UploadIssue):
        svc.recover(LIB, ACTOR, plan.operationId, item, action="restore", token=recovery_token(record, record["files"][0]))
    assert cloud.calls.count(("delete_candidate", "old-a")) == 1 and cloud.docs == {"old-a"}
    assert ("delete", "old-a") not in cloud.calls


@pytest.mark.parametrize("rename", [False, True])
def test_candidate_legacy_cleanup_with_no_intent_never_resends_or_reopens(rename):
    from app.services.material_mutations import recovery_token
    svc, cloud, plan, _, _ = start_candidate_cleanup(rename=rename)
    record, version = svc.required(cloud, LIB, ACTOR, plan.operationId)
    row = record["files"][0]
    row.pop("candidateCleanupVersion")
    assert svc.write(cloud, paths(LIB, ACTOR), record, version)
    assert step(svc, plan, 3)["files"][0]["stage"] == "removing_candidate"
    assert ("delete_candidate", "old-a") not in cloud.calls
    cloud.visible.clear()
    assert step(svc, plan, 2)["state"] == "restored"
    cloud.visible.add("old-a")
    record, _ = svc.required(cloud, LIB, ACTOR, plan.operationId)
    with pytest.raises(UploadIssue):
        svc.recover(LIB, ACTOR, plan.operationId, row["fileId"],
                    action="restore", token=recovery_token(record, record["files"][0]))
    assert ("delete_candidate", "old-a") not in cloud.calls


def test_old_restore_retry_cannot_rewrite_restored_original_after_candidate_send(monkeypatch):
    svc, cloud, plan, _, _ = start_candidate_cleanup()
    cloud.failure = ("candidate_lost", "old-a")
    step(svc, plan)
    record, version = svc.required(cloud, LIB, ACTOR, plan.operationId)
    assert record["files"][0]["candidateDeleteDispatchToken"]
    record["files"][0]["stage"] = "restoring_source"
    assert svc.write(cloud, paths(LIB, ACTOR), record, version)
    monkeypatch.setattr(cloud, "restore_source", lambda *a, **kw: pytest.fail("rewrote a restored generation"))
    assert step(svc, plan, 3)["files"][0]["stage"] == "removing_candidate"
    cloud.visible.clear()
    assert step(svc, plan, 3)["state"] == "restored"
    assert cloud.calls.count(("delete_candidate", "old-a")) == 1


def test_candidate_explicit_rejection_only_retries_approved_candidate():
    svc, cloud, plan, _, _ = start_candidate_cleanup(rename=True)
    cloud.failure = ("candidate_rejected", "old-a")
    rejected = step(svc, plan)
    assert rejected["state"] == "failed" and rejected["retryable"]
    row = svc.required(cloud, LIB, ACTOR, plan.operationId)[0]["files"][0]
    assert row["stage"] == "removing_candidate" and "candidateDeleteDispatchToken" not in row
    assert svc.retry_once(LIB, ACTOR, plan.operationId)[1]
    assert step(svc, plan, 3)["state"] == "restored" and cloud.docs == {"old-a"}
    assert cloud.calls.count(("delete_candidate", "old-a")) == 2
    assert ("delete", "old-a") not in cloud.calls


def test_candidate_appearing_during_final_observation_before_any_delete_is_retired_once():
    svc, cloud, plan, _, _ = start_candidate_cleanup()
    cloud.visible.clear()
    assert step(svc, plan)["files"][0]["stage"] == "verifying_restoration"
    cloud.visible.add("old-a")
    assert step(svc, plan)["files"][0]["stage"] == "removing_candidate"
    assert step(svc, plan, 3)["state"] == "restored"
    assert cloud.calls.count(("delete_candidate", "old-a")) == 1


def test_candidate_not_sent_after_checkpoint_can_continue_once_search_recovers(monkeypatch):
    svc, cloud, plan, _, _ = start_candidate_cleanup()
    send = cloud.remove_candidate
    def interrupted(f, restored, preserved, *, before_delete, on_unsent, **kw):
        assert before_delete()
        assert svc.required(cloud, LIB, ACTOR, plan.operationId)[0]["files"][0]["candidateDeleteDispatchToken"]
        on_unsent()
        raise SearchObservationPending("旧版を確認中です。")
    monkeypatch.setattr(cloud, "remove_candidate", interrupted)
    assert step(svc, plan)["state"] == "running"
    assert "candidateDeleteDispatchToken" not in svc.required(cloud, LIB, ACTOR, plan.operationId)[0]["files"][0]
    monkeypatch.setattr(cloud, "remove_candidate", send)
    assert step(svc, plan, 3)["state"] == "restored"
    assert cloud.calls.count(("delete_candidate", "old-a")) == 1 and ("delete", "old-a") not in cloud.calls


@pytest.mark.parametrize("saved_stage", ["removing_candidate", "verifying_restoration"])
def test_legacy_repair_does_not_unlock_while_original_import_is_pending(saved_stage):
    svc, cloud, plan, _, _ = start_candidate_cleanup()
    record, version = svc.required(cloud, LIB, ACTOR, plan.operationId)
    row = record["files"][0]
    for key in ("candidateCleanupVersion", "importTerminal", "importResult"):
        row.pop(key, None)
    row.update(stage=saved_stage, operation="operation-old-a")
    assert svc.write(cloud, paths(LIB, ACTOR), record, version)
    cloud.failure = None
    cloud.pending_import = True
    cloud.visible.clear()
    assert cloud.previous_submission(row["frozen"], row) == ("pending", None)
    assert step(svc, plan, 3)["files"][0]["stage"] == "awaiting_restore"
    from app.services.material_mutations import locked_resources
    for key in locked_resources(LIB, row):
        owner, _ = cloud.storage.receipt(key)
        assert owner and "available" not in owner
    cloud.pending_import = False
    assert step(svc, plan, 4)["state"] == "restored"
    assert ("delete_candidate", "old-a") not in cloud.calls
    assert all(cloud.storage.receipt(key)[0] == {"available": True} for key in locked_resources(LIB, row))


@pytest.mark.parametrize("saved_stage", ["removing_candidate", "verifying_restoration", "restored"])
def test_legacy_restore_without_pinned_generation_never_starts_a_new_cleanup(saved_stage):
    svc, cloud, plan, _, _ = start_candidate_cleanup()
    record, version = svc.required(cloud, LIB, ACTOR, plan.operationId)
    row = record["files"][0]
    for key in ("candidateCleanupVersion", "restoredOld", "importTerminal", "importResult"):
        row.pop(key, None)
    row["stage"] = saved_stage
    assert svc.write(cloud, paths(LIB, ACTOR), record, version)
    state = step(svc, plan, 3)
    assert state["state"] == "failed" and not state["retryable"]
    assert "文書IDを確認できません" in state["files"][0]["error"]
    assert not svc.retry_once(LIB, ACTOR, plan.operationId)[1]
    assert ("delete_candidate", "old-a") not in cloud.calls
    assert "old-a" in cloud.visible and cloud.docs == {"old-a"}


@pytest.mark.parametrize("guarded_stage", ["restoring_source", "removing_candidate"])
def test_repair_guard_retries_its_own_stage_without_another_restore_or_import(monkeypatch, guarded_stage):
    svc, cloud, plan, _, _ = start_candidate_cleanup()
    if guarded_stage == "restoring_source":
        record, version = svc.required(cloud, LIB, ACTOR, plan.operationId)
        row = record["files"][0]
        row["stage"] = guarded_stage
        for key in ("candidateCleanupVersion", "restoredOld", "keptCurrentOriginal"):
            row.pop(key)
        assert svc.write(cloud, paths(LIB, ACTOR), record, version)
    method = "restore_source" if guarded_stage == "restoring_source" else "remove_candidate"
    unblocked = getattr(cloud, method)
    def blocked(*args, **kwargs):
        raise DeletionBlocked("保護または参照のため続行できません。")
    monkeypatch.setattr(cloud, method, blocked)
    failed = step(svc, plan)
    row = failed["files"][0]
    assert failed["retryable"] and row["stage"] == guarded_stage and "recoveryActions" not in row
    monkeypatch.setattr(cloud, method, unblocked)
    assert svc.retry_once(LIB, ACTOR, plan.operationId)[1]
    assert step(svc, plan, 5)["state"] == "restored"
    assert cloud.calls.count(("delete_candidate", "old-a")) == cloud.calls.count(("submit", "old-a")) == 1


def test_candidate_lost_receipt_does_not_block_restoration_of_other_file():
    svc, cloud, plan, _ = setup(ids=("one", "two"))
    cloud.parsed_failure = lambda *args, **kwargs: "PDF を解析できません。"
    failed = step(svc, plan, 12)
    assert failed["failedCount"] == 2
    for row in failed["files"]:
        assert svc.recover(LIB, ACTOR, plan.operationId, row["fileId"], action="restore", token=row["recoveryToken"])[1]
    cloud.visible.update(("one", "two"))
    cloud.failure = ("candidate_lost", "one")
    progressed = step(svc, plan, 24)
    first, second = progressed["files"]
    assert first["stage"] == "removing_candidate" and second["stage"] == "restored"
    cloud.visible.clear()
    assert step(svc, plan, 4)["restoredCount"] == 2
    assert sorted(i for action, i in cloud.calls if action == "delete_candidate") == ["one", "two"]


def test_candidate_receipt_lease_successor_only_observes_after_dispatch_intent(monkeypatch):
    from app.services.material_mutations import LEASE_SECONDS
    svc, cloud, plan, clock, _ = start_candidate_cleanup()
    entered, release = Event(), Event()
    remove = cloud.remove_candidate
    def stop_after_checkpoint(*args, before_delete, **kw):
        def interrupted():
            won = before_delete()
            entered.set()
            assert release.wait(30)
            return won
        return remove(*args, before_delete=interrupted, **kw)
    monkeypatch.setattr(cloud, "remove_candidate", stop_after_checkpoint)
    with ThreadPoolExecutor(max_workers=1) as workers:
        first = workers.submit(step, svc, plan)
        try:
            assert entered.wait(30)
            clock[0] += LEASE_SECONDS + 1
            assert step(svc, plan, 2)["files"][0]["stage"] == "removing_candidate"
            assert ("delete_candidate", "old-a") not in cloud.calls
        finally:
            release.set()
        first.result(timeout=30)
    assert step(svc, plan, 3)["state"] == "restored"
    assert cloud.calls.count(("delete_candidate", "old-a")) == 1


def test_old_ambiguous_retry_marker_cannot_issue_another_import():
    svc, cloud, plan, _ = setup()
    step(svc, plan, 2)
    record, version = svc.required(cloud, LIB, ACTOR, plan.operationId)
    old = record["files"][0]
    old.update(stage="submitting", error="受付を確認してください。", resubmitOnRetry=True)
    svc.write(cloud, paths(LIB, ACTOR), record, version)
    assert svc.retry_once(LIB, ACTOR, plan.operationId)[1]
    assert step(svc, plan, 2)["files"][0]["stage"] == "submitting"
    assert not any(call[0] == "submit" for call in cloud.calls)
    cloud.visible.add("old-a")
    assert step(svc, plan, 6)["state"] == "completed"
    assert not any(call[0] == "submit" for call in cloud.calls)


def test_restart_before_post_two_workers_resume_same_attempt_with_one_vertex_call(monkeypatch):
    from app.repositories import material_registration
    index = material_registration.RegistrationIndex(LIB)
    index.http = object()  # All storage and Vertex transports are local fakes.
    svc, cloud, plan, _ = setup()
    step(svc, plan, 2)
    row = svc.required(cloud, LIB, ACTOR, plan.operationId)[0]["files"][0]
    uri = f"gs://{LIB.bucket}/{paths(LIB, ACTOR)}/mutations/{plan.operationId}/{row['fileId']}/manifest.jsonl"
    token = str(uuid4())
    store = cloud.storage
    monkeypatch.setattr(material_registration, "MaterialStorage", lambda *_: store)
    store._insert = lambda *_: SimpleNamespace(raise_for_status=lambda: None)
    index.prepare_submission(uri, token)
    row.update(uncertain=True, attemptToken=token)
    both_read_ready = Barrier(2)
    def ready(f, attempt):
        confirmed = index.dispatch_ready(uri, attempt)
        both_read_ready.wait(timeout=5)
        return confirmed
    cloud.dispatch_ready = ready
    imports = []
    op = LIB.resource + "/branches/0/operations/test-import"
    def api(method, path, **kwargs):
        assert method == "POST" and path.endswith(":import")
        imports.append(kwargs["json"])
        return {"name": op}
    index._api = api
    cloud.submit = lambda f, attempt: index.submit_manifest(uri, attempt_token=attempt)
    copies = [deepcopy(row), deepcopy(row)]
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda entry: svc.import_step(cloud, entry["frozen"], entry, lambda: True), copies))
    assert len(imports) == 1 and imports[0]["errorConfig"]["gcsPrefix"] == uri.removesuffix("manifest.jsonl") + "import-errors/" + token + "/"
    assert sum(entry.get("operation") == op for entry in copies) == 1
    assert not index.dispatch_ready(uri, token)
    receipt, _ = store.receipt(index._operation_receipt(index._attempt_prefix(uri, token)))
    assert receipt == {"manifest": uri, "attempt": token, "operation": op}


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
    result = step(svc, plan, 3)
    assert result["state"] == "running" and result["files"][0]["stage"] == "verifying_absence"
    assert cloud.docs == {"untouched"}
    svc.retry_once(LIB, ACTOR, plan.operationId)
    assert step(svc, plan, 3)["state"] == "completed"
    assert cloud.docs == {"untouched"}
    assert cloud.calls.count(("actually_deleted", "target")) == 1


@pytest.mark.parametrize(("action", "rename"), [("delete", False), ("replace", False), ("replace", True)])
def test_lost_index_response_with_old_document_still_visible_never_reissues_delete(action, rename):
    svc, cloud, plan, clock = setup(action, ("target",), rename=rename)
    if action == "replace":
        assert step(svc, plan, 6)["files"][0]["stage"] == "verifying_new"
        cloud.visible.add("target")
    sent = []
    def lose_ack(doc_id):
        sent.append(doc_id)
        raise ConnectionError("the provider has received the call; the document GET still lags")
    cloud._delete_id = lose_ack
    status = step(svc, plan, 12)
    assert sent == ["target"] and status["files"][0]["stage"] == "verifying_absence"
    record, _ = svc.required(cloud, LIB, ACTOR, plan.operationId)
    assert record["files"][0]["deleteDispatchToken"]
    clock[0] += OBSERVATION_SECONDS + 1
    state = step(svc, plan)
    assert state["state"] == "failed" and "再送しません" in state["files"][0]["error"]
    assert "recoveryActions" not in state["files"][0]
    svc.retry_once(LIB, ACTOR, plan.operationId)
    assert step(svc, plan, 2)["state"] == "running" and sent == ["target"]
    cloud.docs.remove("target")
    cloud.old_hits.add("target")
    assert step(svc, plan)["state"] == "running" and sent == ["target"]
    cloud.old_hits.clear()
    assert step(svc, plan)["state"] == "completed" and sent == ["target"]
    assert cloud.calls.count(("submit", "target")) == (1 if action == "replace" else 0)
    assert cloud.calls.count(("source", "target")) == (1 if action == "delete" or rename else 0)


@pytest.mark.parametrize("saved_stage", ["removing_old_document", "removing_old_source"])
@pytest.mark.parametrize("rename", [False, True])
def test_old_replacement_with_no_delete_receipt_only_observes_before_retiring_source(saved_stage, rename):
    svc, cloud, plan, clock = setup(rename=rename)
    assert step(svc, plan, 6)["files"][0]["stage"] == "verifying_new"
    record, version = svc.required(cloud, LIB, ACTOR, plan.operationId)
    record["files"][0]["stage"] = saved_stage
    assert svc.write(cloud, paths(LIB, ACTOR), record, version)
    cloud.visible.add("old-a")
    assert step(svc, plan)["files"][0]["stage"] == saved_stage
    clock[0] += OBSERVATION_SECONDS + 1
    stopped = step(svc, plan)
    assert stopped["state"] == "failed" and "再送しません" in stopped["files"][0]["error"]
    assert svc.retry_once(LIB, ACTOR, plan.operationId)[1]
    assert step(svc, plan)["files"][0]["stage"] == saved_stage
    assert "old-a" in cloud.origins and ("delete", "old-a") not in cloud.calls
    cloud.docs.remove("old-a")
    assert step(svc, plan, 3)["state"] == "completed"
    assert ("delete", "old-a") not in cloud.calls
    assert cloud.calls.count(("source", "old-a")) == (1 if rename else 0)


@pytest.mark.parametrize("rename", [False, True])
def test_replacement_can_retry_definitively_rejected_delete_without_reimport(rename):
    svc, cloud, plan, _ = setup(rename=rename)
    assert step(svc, plan, 6)["files"][0]["stage"] == "verifying_new"
    cloud.visible.add("old-a")
    cloud.failure = ("delete", "old-a")
    failed = step(svc, plan, 12)
    assert failed["state"] == "failed" and failed["retryable"]
    record, _ = svc.required(cloud, LIB, ACTOR, plan.operationId)
    assert record["files"][0]["stage"] == "deleting_document" and "deleteDispatchToken" not in record["files"][0]
    assert svc.retry_once(LIB, ACTOR, plan.operationId)[1]
    assert step(svc, plan, 3)["state"] == "completed"
    assert cloud.calls.count(("delete", "old-a")) == 2
    assert cloud.calls.count(("actually_deleted", "old-a")) == cloud.calls.count(("submit", "old-a")) == 1


def test_unsent_after_saved_intent_can_continue_when_successor_reappears(monkeypatch):
    svc, cloud, plan, _ = setup()
    assert step(svc, plan, 6)["files"][0]["stage"] == "verifying_new"
    cloud.visible.add("old-a")
    send = cloud.delete_document_after_source

    def search_interrupted(frozen, *, before_delete, on_unsent, successor_cursor):
        assert before_delete()
        assert svc.required(cloud, LIB, ACTOR, plan.operationId)[0]["files"][0]["deleteDispatchToken"]
        on_unsent()
        raise SearchObservationPending("再確認中")

    monkeypatch.setattr(cloud, "delete_document_after_source", search_interrupted)
    waiting = step(svc, plan, 8)
    assert waiting["state"] == "running" and waiting["files"][0]["stage"] == "deleting_document"
    assert "deleteDispatchToken" not in svc.required(cloud, LIB, ACTOR, plan.operationId)[0]["files"][0]
    assert ("delete", "old-a") not in cloud.calls
    monkeypatch.setattr(cloud, "delete_document_after_source", send)
    assert step(svc, plan, 3)["state"] == "completed"
    assert cloud.calls.count(("delete", "old-a")) == cloud.calls.count(("submit", "old-a")) == 1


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
    step(svc, plan)
    # Reopen a historical index-first deletion after its index DELETE was saved.
    record, version = svc.required(cloud, LIB, ACTOR, plan.operationId)
    record["files"][0]["stage"] = "removing_old_source"
    cloud.docs.clear()
    assert svc.write(cloud, paths(LIB, ACTOR), record, version)
    cloud.origins["old-a"] = {**cloud.origins["old-a"], "generation": "999"}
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


def test_late_freeze_failure_keeps_successor_reservations(monkeypatch):
    from app.services.material_mutations import LEASE_SECONDS

    svc, cloud, plan, clock = setup()
    freeze = cloud.freeze

    def finish_after_takeover(*args):
        monkeypatch.setattr(cloud, "freeze", freeze)
        clock[0] += LEASE_SECONDS + 1
        successor = svc.advance(LIB, ACTOR, plan.operationId)
        assert successor["state"] == "reviewing_metadata"
        raise VersionConflict("previous worker finished late")

    monkeypatch.setattr(cloud, "freeze", finish_after_takeover)
    assert svc.advance(LIB, ACTOR, plan.operationId)["state"] == "reviewing_metadata"
    other = "second@example.invalid"
    competing = inputs(cloud, actor=other)
    svc.create(LIB, other, competing)
    row = svc.advance(LIB, other, competing.operationId)["files"][0]
    assert row.get("errorKind") == "path_conflict"
    assert cloud.calls.count(("freeze", "old-a")) == 1


@pytest.mark.parametrize("resume", ["retry", "restore"])
def test_failed_freeze_reservation_rechecks_concurrent_recovery(monkeypatch, resume):
    svc, cloud, plan, _ = setup()
    freeze = cloud.freeze

    def fail_freeze(*_):
        if resume == "restore":
            raise OriginalChanged("original changed")
        raise VersionConflict("freezing failed")

    monkeypatch.setattr(cloud, "freeze", fail_freeze)
    failed = svc.advance(LIB, ACTOR, plan.operationId)["files"][0]
    assert failed["status"] == "failed"
    monkeypatch.setattr(cloud, "freeze", freeze)
    other = "second@example.invalid"
    competing = inputs(cloud, actor=other)
    svc.create(LIB, other, competing)
    save = cloud.storage.save_receipt
    resumed = []

    def reclaim_after_owner_resumes(key, value, version, metadata):
        if not resumed and value.get("operationId") == str(competing.operationId) and "fileId" in value:
            resumed.append(True)
            if resume == "retry":
                assert svc.retry_once(LIB, ACTOR, plan.operationId)[1]
            else:
                assert svc.recover(LIB, ACTOR, plan.operationId, failed["fileId"], action="restore",
                                   token=failed["recoveryToken"])[1]
            assert svc.advance(LIB, ACTOR, plan.operationId)["files"][0]["stage"] in {
                "reviewing_metadata", "verifying_restoration",
            }
        return save(key, value, version, metadata)

    monkeypatch.setattr(cloud.storage, "save_receipt", reclaim_after_owner_resumes)
    row = svc.advance(LIB, other, competing.operationId)["files"][0]
    assert resumed
    assert row.get("errorKind") == "path_conflict"
