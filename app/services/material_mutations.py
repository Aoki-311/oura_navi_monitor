"""Durable, per-file receipts for confirmed document replacement and deletion."""
from contextlib import contextmanager
from functools import partial
from math import isfinite
from time import time
from typing import Literal
from unicodedata import normalize
from uuid import UUID, uuid4

from pydantic import Field, StrictBool, ValidationError, model_validator

from app.domain.material_paths import MaterialPathConflict, citation_paths, comparison_path, destination, path_reservation
from app.domain.rag_diagnostics import import_guidance
from app.domain.rag_versions import SearchObservationPending, VersionConflict, digest
from app.repositories.material_catalog import CLOUD_ERRORS, authenticated_session, business_file
from app.repositories.material_registration import DocumentParseFailure, ImportAlreadyClaimed, ImportRejected
from app.repositories.material_mutations import (
    DeletionBlocked, IndexDeleteRejected, MutationCloud, OriginalChanged, SourceDeleteUnconfirmed,
)
from app.repositories.material_lineage import record_retirement
from app.services.material_dispatch import DispatchReceipts, dispatch_view, require_dispatch_worker, retain_terminal_dispatch, validate_dispatch
from app.services.material_upload_batches import (
    MAX_FILES, MaterialUploadBatches, OldObject, StoredOwner, StrictRequest, UploadIssue, claim_workflow, paths, timestamp,
)

LEASE_SECONDS = 600
OBSERVATION_SECONDS = 900
STAGES = {"queued", "freezing", "promoting", "submitting", "awaiting_import", "verifying_new",
          "removing_old_document", "removing_old_source", "deleting_source", "deleting_document",
          "verifying_absence", "completed"}
IMPORT_OBSERVATION_STAGES = {"submitting", "awaiting_import", "verifying_new"}
REPAIR_STAGES = {"awaiting_restore", "restoring_source", "removing_candidate", "verifying_restoration"}
DELETE_STAGES = STAGES - {"promoting", "submitting", "awaiting_import", "verifying_new"}

STAGES |= REPAIR_STAGES | {"reviewing_metadata", "restored"}
DELETE_STAGES |= {"restoring_source", "verifying_restoration", "restored", "verifying_retained_original"}
STAGES.add("verifying_retained_original")


class MutationItem(StrictRequest):
    fileId: UUID
    old: OldObject
    deleteSelection: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class MutationPlan(StrictRequest):
    operationId: UUID
    action: Literal["replace", "delete"]
    confirmed: StrictBool
    items: list[MutationItem] = Field(min_length=1, max_length=MAX_FILES)
    batchId: UUID | None = None

    @model_validator(mode="after")
    def check(self):
        if not self.confirmed:
            raise ValueError("処理する資料を確認してください。")
        if self.batchId != (self.operationId if self.action == "replace" else None):
            raise ValueError("アップロードした資料と処理の受付番号を確認してください。")
        for values in ([r.fileId for r in self.items], [r.old.docId for r in self.items],
                       [normalize("NFC", r.old.path).casefold() for r in self.items]):
            if len(set(values)) != len(values):
                raise ValueError("同じ資料が複数回選択されています。")
        return self


def row_status(entry):
    if entry.get("error"):
        return "failed"
    if entry["stage"] in {"completed", "restored", "reviewing_metadata"}:
        return entry["stage"]
    return "pending" if entry["stage"] == "queued" else "running"


def can_retry(row):
    if row.get("errorKind") == "restore_identity_unknown":
        return False
    if row.get("errorKind") in {"delete_blocked", "delete_conflict"} and row.get("frozen") and row["stage"] in {
            "deleting_source", "deleting_document", "removing_old_document", "removing_old_source"}:
        # Recheck the approved stage. Both legacy stages observe the prior index
        # DELETE; a retired source or in-flight index request is never sent again.
        return bool(row.get("error"))
    if row["stage"] in REPAIR_STAGES:
        return bool(row.get("error"))
    return bool(row.get("error")) and row.get("errorKind") not in {
        "original_changed", "legacy_approval", "retained_source", "parse_failure", "delete_blocked", "delete_conflict"}


def summary(record):
    statuses = [row_status(row) for row in record["files"]]
    if any(v in {"running", "pending"} for v in statuses):
        state = "running"
    elif "reviewing_metadata" in statuses:
        state = "reviewing_metadata"
    elif "failed" in statuses:
        state = "failed"
    elif "restored" in statuses:
        state = "restored"
    else:
        state = "completed"
    return {**{k: record[k] for k in ("operationId", "library", "bu", "action", "updatedAt")},
            "state": state, "retryable": state == "failed" and any(can_retry(row) for row in record["files"]), "fileCount": len(statuses),
            "completedCount": statuses.count("completed"), "failedCount": statuses.count("failed"),
            "restoredCount": statuses.count("restored")}


def review_token(record, row):
    frozen = row["frozen"]
    approved = [record["binding"], row["fileId"], row.get("attemptId"), frozen["oldDigest"],
                frozen["old"]["generation"], frozen.get("oldMetageneration"), frozen["staged"]["generation"],
                frozen["metadataReview"]["digest"], frozen["newRow"]]
    if frozen.get("approvalFormat") == 2:
        approved.extend([frozen["archive"], frozen["manifestGeneration"]])
    return digest(approved)


def candidate_delete_observe_only(row):
    # A pre-gate worker may already have sent DELETE before it saved progress.
    return bool(row.get("candidateDeleteDispatchToken")) or row.get("candidateCleanupVersion") != 1


def recovery_actions(row):
    if row["stage"] in REPAIR_STAGES:
        # Retry the exact saved step after a hold or reference is resolved.
        # Starting recovery again could overwrite the restored generation.
        return []
    if row.get("uncertain") and row.get("errorKind") not in {"original_changed", "parse_failure"}:
        return []
    if row.get("errorKind") == "retained_source":
        return ["retain"]
    if row.get("deleteDispatchToken") or (row.get("approved") and row["stage"] in {
            "removing_old_document", "removing_old_source"}):
        # The provider may still remove the old ID. Do not restore or reuse it
        # while an unacknowledged deletion can still arrive.
        return []
    if row.get("errorKind") == "path_conflict" and row.get("uploaded"):
        return ["restore"]
    if not row.get("uploaded"):
        if row.get("errorKind") == "original_changed" and row["stage"] in {
                "freezing", "deleting_source", "deleting_document", "removing_old_document"}:
            return ["restore"]
        return []
    if row["stage"] == "restored":
        return ["correct", "reselect"]
    if row["stage"] == "reviewing_metadata" and not row.get("errorKind"):
        return ["restore"]
    if row.get("errorKind") in {"delete_blocked", "delete_conflict"} and row["stage"] in {
            "freezing", "reviewing_metadata", "promoting", "deleting_source", "deleting_document"}:
        return ["restore"]
    if row.get("errorKind") in {"original_changed", "legacy_approval"}:
        return ["reselect", "restore"] if row["stage"] in {"freezing", "reviewing_metadata", "promoting"} else ["restore"]
    return ["restore"] if row.get("errorKind") in {"import_rejected", "parse_failure"} else []


def recovery_token(record, row):
    # An acknowledged POST and a later observation describe the same failed
    # candidate. Changes to the original, approved row or attempt still expire consent.
    stage = row["stage"]
    if row.get("errorKind") == "parse_failure" and stage in IMPORT_OBSERVATION_STAGES:
        stage = ["failed_import", row["frozen"]["newRow"]["id"], row["uploaded"]["generation"], row["uploaded"]["sha256"]]
    return digest([record["binding"], row["fileId"], row.get("attemptId"), row["old"], stage,
                   row.get("errorKind"), row.get("restoredOld"), row.get("frozen", {}).get("oldDigest")])


def public(record, now=None):
    def present(row):
        data = {"fileId": row["fileId"], "path": row["old"]["path"], "oldDocumentId": row["old"]["docId"],
                "stage": row["stage"], "status": row_status(row), "error": row.get("error", "")}
        if record["action"] == "delete":
            data["approvedGeneration"] = row["old"]["generation"]
        if row.get("errorKind") in {"parse_failure", "import_rejected", "original_changed", "path_conflict", "delete_blocked", "delete_conflict",
                                    "legacy_approval", "retained_source", "source_delete_unconfirmed", "manual_confirmation_required"}:
            data["errorKind"] = row["errorKind"]
        frozen = row.get("frozen") or {}
        if row.get("uploaded"):
            data["newPath"] = destination((frozen.get("staged") or row["uploaded"])["targetPath"], row["old"])
            if frozen.get("newRow"):
                data["newDocumentId"] = frozen["newRow"]["id"]
        if frozen.get("metadataReview"):
            data["metadataReview"] = {**frozen["metadataReview"], "digest": review_token(record, row)}
        actions = recovery_actions(row)
        if actions:
            data.update(recoveryActions=actions, recoveryToken=recovery_token(record, row))
        if row.get("restoredOld") and row["stage"] == "restored":
            data.update(currentOld=row["restoredOld"], keptCurrentOriginal=bool(row.get("keptCurrentOriginal")))
            data["restoredReplacement"] = bool(row.get("approved") and row.get("uploaded"))
        if row.get("keptConcurrentSource"):
            data["keptConcurrentSource"] = True
        return data
    result = {**summary(record), "files": [present(row) for row in record["files"]]}
    if result["state"] == "running":
        result["dispatch"] = dispatch_view(record, time() if now is None else now)
    return result


def receipt_path(base, operation_id):
    return f"{base}/mutations/{UUID(str(operation_id))}.json"


def locked_resources(lib, row, *, citations=True):
    # Canonically equivalent references collide, just as they do on SharePoint.
    names = {comparison_path(row["old"]["path"])}
    if row.get("uploaded"):
        names.add(comparison_path(row["uploaded"]["targetPath"]))
    if citations:
        planned = row.get("frozen", {}).get("newRow") or {}
        names.update(citation_paths(lib, planned.get("structData", {})))
    prefix = f"_monitor_uploads/v1/{lib.bu}/{lib.id}/mutation-reservations/"
    return sorted([path_reservation(lib, name) for name in names] + [prefix + digest(["id", row["old"]["docId"]]) + ".json"])



class MaterialMutations(DispatchReceipts):
    def __init__(self, sessions=authenticated_session, cloud_factory=MutationCloud, clock=time):
        self.sessions = sessions
        self.cloud_factory = cloud_factory
        self.clock = clock

    @contextmanager
    def connection(self, lib):
        with self.sessions() as http:
            yield self.cloud_factory(http, lib)

    @staticmethod
    def inputs(cloud, lib, actor, plan):
        uploads = {}
        if plan.action == "replace":
            base = paths(lib, actor)
            batch, _ = MaterialUploadBatches._read(cloud.storage, f"{base}/batches/{plan.batchId}.json", lib, actor)
            if batch["mode"] != "replace" or batch["state"] != "awaiting_confirmation":
                raise UploadIssue(409, "新版のアップロードを完了してから差し替えてください。")
            uploads = {row["fileId"]: row for row in batch["files"] if row["status"] == "uploaded"}
            if set(uploads) != {str(item.fileId) for item in plan.items}:
                raise UploadIssue(409, "アップロードした新版と旧資料の組み合わせを確認してください。")
        rows = []
        for item in plan.items:
            old = item.old.model_dump()
            if not business_file(lib, old["path"]) or len(old["path"].encode()) > 1024:
                raise UploadIssue(400, "選択した資料庫の原本を指定してください。")
            file_id = str(item.fileId)
            upload = uploads.get(file_id)
            if upload and upload["old"] != old:
                raise UploadIssue(409, "旧資料の照合結果がアップロード時と一致しません。")
            rows.append({"fileId": file_id, "old": old, "uploaded": upload, "stage": "queued"})
        # Avoid interlocking rows or writing another row's original in one batch.
        resources = [key for row in rows for key in locked_resources(lib, row)]
        if len(resources) != len(set(resources)):
            raise UploadIssue(409, "ほかの行の原本と保存先が重複しています。対象を選び直してください。")
        return rows

    def read(self, cloud, lib, actor, operation_id):
        base = paths(lib, actor)
        key = str(UUID(str(operation_id)))
        record, generation = cloud.storage.receipt(receipt_path(base, key))
        if record is None:
            return None, generation
        try:
            validate_dispatch(record)
            plan = MutationPlan.model_validate(record["plan"])
            if (record["operationId"] != key or str(plan.operationId) != key or record["library"] != lib.id
                    or record["bu"] != lib.bu or record["action"] != plan.action
                    or record["binding"] != digest([base, record["plan"]])):
                raise ValueError("operation scope")
            rows = self.inputs(cloud, lib, actor, plan)
            stages = STAGES if plan.action == "replace" else DELETE_STAGES
            for selected, expected, entry in zip(plan.items, rows, record["files"], strict=True):
                if "attemptId" in entry:
                    UUID(entry["attemptId"])
                    self.validate_attempt(cloud, lib, actor, plan, expected, entry)
                if record.get("deleteConfirmationVersion") == 1:
                    rejected_at_intake = (entry.get("errorKind") == "delete_blocked" and entry["stage"] == "freezing"
                                          and "deleteApproval" not in entry)
                    if not rejected_at_intake and (not selected.deleteSelection or selected.deleteSelection != entry.get("deleteApproval")):
                        raise ValueError("missing delete selection")
                if (any(expected[k] != entry[k] for k in ("fileId", "old", "uploaded"))
                        or entry["stage"] not in stages or not isinstance(entry.get("error", ""), str)):
                    raise ValueError("file binding")
                if "frozen" in entry:
                    cloud.assert_bound(entry["frozen"], entry["old"], entry["uploaded"], base, key, entry.get("attemptId", entry["fileId"]))
                    if plan.action == "delete" and entry.get("deleteApproval") and (
                            entry["frozen"].get("deleteApproval") != entry["deleteApproval"]):
                        raise ValueError("delete approval changed")
                if "deleteDispatchToken" in entry and str(UUID(entry["deleteDispatchToken"])) != entry["deleteDispatchToken"]:
                    raise ValueError("invalid index delete intent")
                if entry.get("deleteDispatchToken") and entry["stage"] in {
                        "deleting_document", "deleting_source", "removing_old_document", "removing_old_source"}:
                    entry["stage"] = "verifying_absence"
                if "candidateCleanupVersion" in entry and (
                        type(entry["candidateCleanupVersion"]) is not int or entry["candidateCleanupVersion"] != 1
                        or not entry.get("uploaded")):
                    raise ValueError("invalid restore cleanup binding")
                if "candidateDeleteDispatchToken" in entry and (
                        entry.get("candidateCleanupVersion") != 1 or
                        str(UUID(entry["candidateDeleteDispatchToken"])) != entry["candidateDeleteDispatchToken"]):
                    raise ValueError("invalid restored candidate delete intent")
                if "frozen" not in entry and entry["stage"] not in {"queued", "freezing", "restoring_source", "verifying_restoration", "restored"}:
                    raise ValueError("missing frozen plan")
                if "operation" in entry and not isinstance(entry["operation"], str):
                    raise ValueError("operation name")
                if "lease" in entry:
                    UUID(entry["lease"])
                    if not isfinite(entry["leaseUntil"]):
                        raise ValueError("invalid lease")
                if "since" in entry and not isfinite(entry["since"]):
                    raise ValueError("invalid timer")
                if "attemptToken" in entry and str(UUID(entry["attemptToken"])) != entry["attemptToken"]:
                    raise ValueError("invalid import attempt")
                if "holdingSources" in entry and (entry["holdingSources"] is not True or not entry.get("attemptToken")):
                    raise ValueError("invalid replacement protection")
                if "importTerminal" in entry and (entry["importTerminal"] is not True
                                                   or not (entry.get("operation") or entry.get("attemptToken"))):
                    raise ValueError("invalid import outcome")
                if "importResult" in entry:
                    result = entry["importResult"]
                    if (not entry.get("importTerminal") or result["state"] not in {"succeeded", "failed"}
                            or not isinstance(result.get("diagnostic"), (dict, type(None)))):
                        raise ValueError("invalid terminal receipt")
                # A legacy cleanup could have sent DELETE even when its
                # restored generation was lost. It must never be interpreted
                # as a new restoration just because importTerminal is absent.
                if entry.get("uploaded") and ("restoredOld" in entry or entry["stage"] in {
                        "removing_candidate", "verifying_restoration", "restored"} or entry.get("candidateCleanupVersion")):
                    try:
                        restored = OldObject.model_validate(entry.get("restoredOld"))
                        if (restored.path, restored.docId) != (entry["old"]["path"], entry["old"]["docId"]):
                            raise ValueError("restored target changed")
                    except ValueError:
                        entry.update(stage="verifying_restoration", errorKind="restore_identity_unknown",
                                     error="復元した旧版の保存先・版・文書IDを確認できません。管理者に確認を依頼してください。")
                        continue
                    if entry["stage"] == "restoring_source":
                        # The original was already restored. Resume from its
                        # pinned generation even if an old retry moved back a step.
                        entry["stage"] = "removing_candidate" if entry.get("frozen") else "verifying_restoration"
                # Older workers could start restoring while an acknowledged
                # import was still running. Wait for proof before resuming.
                if (entry["stage"] in REPAIR_STAGES - {"awaiting_restore"} and not entry.get("importTerminal")
                        and any(entry.get(k) for k in ("operation", "attemptToken", "uncertain"))):
                    entry["stage"] = "awaiting_restore"
        except (ValueError, KeyError, TypeError, AttributeError, ValidationError) as exc:
            raise UploadIssue(409, "保存した受付の内容を確認できません。管理者にお問い合わせください。") from exc
        return record, generation

    @staticmethod
    def corrected_upload(cloud, lib, actor, batch_id, file_id):
        batch_id, file_id = str(UUID(str(batch_id))), str(UUID(str(file_id)))
        base = paths(lib, actor)
        batch, _ = MaterialUploadBatches._read(cloud.storage, f"{base}/batches/{batch_id}.json", lib, actor)
        eligible = [r for r in batch["files"] if r["status"] == "uploaded"]
        if (batch["mode"] != "replace" or batch["state"] != "awaiting_confirmation"
                or len(eligible) != 1 or eligible[0]["fileId"] != file_id):
            raise UploadIssue(409, "この受付の修正版を1件アップロードしてください。")
        return {**eligible[0], "uploadBatchId": batch_id}

    def validate_attempt(self, cloud, lib, actor, plan, expected, entry):
        old = OldObject.model_validate(entry["old"]).model_dump()
        if any(old[k] != expected["old"][k] for k in ("path", "docId")) or not expected.get("uploaded"):
            raise ValueError("reselection changed original identity")
        initial = expected["uploaded"]
        source = initial
        upload_id = str(plan.operationId)
        if entry.get("correctedBatch"):
            upload_id = entry["correctedBatch"]
            source = self.corrected_upload(cloud, lib, actor, upload_id, entry["correctedFile"])
            for key in ("path", "docId"):
                if source["old"][key] != old[key]:
                    raise ValueError("correction changed original identity")
            if normalize("NFC", source["targetPath"]).casefold() != normalize("NFC", initial["targetPath"]).casefold():
                raise ValueError("correction changed destination")
            marker, _ = cloud.storage.receipt(f"{paths(lib, actor)}/replacement-workflows/{upload_id}.json")
            workflow = f"correction:{plan.operationId}:{entry['fileId']}"
            if marker != {"workflow": workflow, "scope": digest([paths(lib, actor), upload_id, workflow])}:
                raise ValueError("correction batch belongs to another operation")
        expected.update(old=old, uploaded={**source, "old": old, "uploadBatchId": upload_id})

    @staticmethod
    def write(cloud, base, record, version):
        record["updatedAt"] = timestamp()
        overview = summary(record)
        retain_terminal_dispatch(record, overview["state"])
        return cloud.storage.save_receipt(receipt_path(base, record["operationId"]), record, version, overview)

    def create(self, lib, actor, plan, *, before_accept=None):
        base = paths(lib, actor)
        operation_id = str(plan.operationId)
        data = plan.model_dump(mode="json")
        # Old plans did not serialize this optional field. Their signed bindings
        # and duplicate POSTs must remain byte-for-byte compatible.
        for item in data["items"]:
            if item.get("deleteSelection") is None:
                item.pop("deleteSelection", None)
        with self.connection(lib) as cloud:
            for _ in range(5):
                existing, generation = self.read(cloud, lib, actor, operation_id)
                if existing:
                    if existing["plan"] != data:
                        raise UploadIssue(409, "この受付番号は別の資料に使用されています。")
                    return self.observed(cloud, lib, existing), False
                rows = self.inputs(cloud, lib, actor, plan)
                if before_accept:
                    before_accept()
                if plan.action == "replace":
                    previous, _ = cloud.storage.receipt(f"{base}/registrations/{operation_id}.json")
                    if previous is not None:
                        raise UploadIssue(409, "この資料はすでに検索登録の受付があります。元の受付で結果をご確認ください。")
                    claim_workflow(cloud.storage, lib, actor, operation_id, "mutation")
                else:
                    inventory = cloud.deletion_inventory() if any(item.deleteSelection for item in plan.items) else None
                    for selected, row in zip(plan.items, rows, strict=True):
                        try:
                            if not selected.deleteSelection or cloud.deletion_approval(row["old"], inventory) != selected.deleteSelection:
                                raise DeletionBlocked("削除対象の版または文書情報が変わりました。資料を選び直してください。")
                            row["deleteApproval"] = selected.deleteSelection
                        except (VersionConflict, *CLOUD_ERRORS) as exc:
                            reason = str(exc) if isinstance(exc, VersionConflict) else "原本と文書IDを照合できません。資料を選び直してください。"
                            row.update(stage="freezing", errorKind="delete_blocked", error=reason)
                record = {"operationId": operation_id, "library": lib.id, "bu": lib.bu, "action": plan.action,
                          "binding": digest([base, data]), "plan": data, "files": rows}
                if plan.action == "delete":
                    record["deleteConfirmationVersion"] = 1
                    self.index_deletions(cloud, lib, base, record)
                if self.write(cloud, base, record, generation):
                    return self.present(record), summary(record)["state"] == "running"
        raise UploadIssue(503, "受付の保存が混み合っています。同じ受付から再試行してください。")

    def required(self, cloud, lib, actor, operation_id):
        record, version = self.read(cloud, lib, actor, operation_id)
        if record is None:
            raise UploadIssue(404, "この資料庫に該当する受付がありません。")
        return record, version

    def get_stored(self, lib, actor, operation_id):
        """Read persisted mutation receipt JSON from GCS without live Vertex AI Search probes."""
        with self.connection(lib) as cloud:
            record, _ = self.required(cloud, lib, actor, operation_id)
            return self.present(record)

    def get(self, lib, actor, operation_id):
        with self.connection(lib) as cloud:
            record, _ = self.required(cloud, lib, actor, operation_id)
            return self.observed(cloud, lib, record)

    def observed(self, cloud, lib, record):
        """Project the current evidence for both reads and already accepted commands."""
        for entry in record["files"]:
            self.apply_projected_failure(cloud, entry)
        view = self.present(record)
        inventory = None

        def snapshot():
            nonlocal inventory
            if inventory is None:
                inventory = cloud.final_inventory()
            return inventory

        for entry, row in zip(record["files"], view["files"]):
            if record["action"] == "delete":
                from app.repositories.material_directory_requests import deletion_view
                row.update(deletion_view(cloud, lib, entry))
                if entry["stage"] == "completed" and row.get("observationOnly"):
                    view["completedCount"] -= 1
                    view["failedCount"] += int(row["status"] == "failed")
                continue
            restoration = self.restored_status(cloud, lib, entry)
            if restoration == "superseded":
                row.update(archivedOriginal=True, recoveryActions=["reselect"])
                continue
            if restoration in {"awaiting_restore", "verifying_restoration", "review"}:
                waiting = restoration != "review"
                row.update(stage=restoration if waiting else "verifying_restoration",
                           status="running" if waiting else "failed", observationOnly=True,
                           recoveryActions=["restore"] if waiting and not candidate_delete_observe_only(entry) else [],
                           recoveryToken=recovery_token(record, entry),
                           error="" if waiting else "現在の資料と復元記録を照合できません。管理者にご確認ください。")
                view["restoredCount"] -= 1
                view["failedCount"] += int(not waiting)
                continue
            if entry["stage"] != "completed" or not entry.get("uploaded"):
                continue
            try:
                live = cloud.completed_observation(entry, snapshot)
            except CLOUD_ERRORS:
                live = {"registrationStatus": "waiting"}
            if live and live["registrationStatus"] == "superseded":
                row.update(archivedOriginal=True, supersededBy=live["supersededBy"])
                continue
            if live is None:
                live = {"registrationStatus": "review", "reasonCode": "identity_conflict",
                        "reason": "この受付と現在の資料を照合できません。"}
            if live["registrationStatus"] == "registered":
                continue
            waiting = live["registrationStatus"] == "waiting"
            code = live.get("reasonCode")
            checking_old = code in {"retired_document_visible", "checking_retired_document", "retired_document_unconfirmed"}
            row.update(stage="verifying_absence" if checking_old else "verifying_new", status="running" if waiting else "failed",
                       error="" if waiting else live.get("reason", "登録内容を確認できません。"), observationOnly=True)
            if code in {"parse_failure", "identity_conflict"} or checking_old:
                row["errorKind"] = code
            view["completedCount"] -= 1
            view["failedCount"] += int(not waiting)
        if view["state"] in {"completed", "restored"} and any(row.get("observationOnly") for row in view["files"]):
            view.update(observationOnly=True, retryable=False,
                        state="running" if any(row["status"] == "running" for row in view["files"]) else "failed")
        return view

    @staticmethod
    def restored_status(cloud, lib, row):
        if row["stage"] != "restored" or not row.get("uploaded") or not row.get("frozen") or not row.get("restoredOld"):
            return None
        from app.services.material_registration_status import observe_restoration
        return observe_restoration(cloud, lib, row["frozen"], row["restoredOld"], bool(row.get("keptCurrentOriginal")), row)

    @staticmethod
    def project_parse_failure(cloud, entry):
        if (not entry.get("frozen") or not entry.get("uploaded")
                or entry.get("errorKind") in {"parse_failure", "original_changed", "legacy_approval", "path_conflict"}
                or entry["stage"] not in IMPORT_OBSERVATION_STAGES):
            return ""
        try:
            reason = cloud.parsed_failure(entry["frozen"], read_only=True)
            if reason or not (entry.get("operation") or entry.get("attemptToken")):
                return reason
            phase, detail = cloud.previous_submission(entry["frozen"], entry, read_only=True)
            if phase == "failed" and (detail or {}).get("parseFailure"):
                return cloud.parsed_failure(entry["frozen"], detail, read_only=True)
        except OriginalChanged:
            raise  # The approved input changed even if the import or search is pending.
        except (VersionConflict, *CLOUD_ERRORS):
            pass  # A read-only observation can report a proven failure only.
        return ""

    def apply_projected_failure(self, cloud, entry):
        try:
            reason = self.project_parse_failure(cloud, entry)
        except OriginalChanged as exc:
            entry.update(error=str(exc), errorKind="original_changed")
            return
        if reason:
            self.mark_parse_failure(entry, reason)

    @staticmethod
    def mark_parse_failure(entry, reason):
        entry.update(error=reason, errorKind="parse_failure", unreadableSha256=entry["uploaded"]["sha256"])
        entry.pop("uncertain", None)

    def present(self, record):
        return public(record, self.clock())

    @contextmanager
    def dispatch_context(self, lib, actor, operation_id):
        with self.connection(lib) as cloud:
            base = paths(lib, actor)
            yield (lambda: self.required(cloud, lib, actor, operation_id),
                   lambda record, version: self.write(cloud, base, record, version), self.present)

    def list(self, lib, actor, cursor=""):
        prefix = paths(lib, actor) + "/mutations/"
        with self.connection(lib) as cloud:
            try:
                raw, next_token = cloud.storage.recent_receipts(prefix, 20, cursor)
            except ValueError as exc:
                raise UploadIssue(400, "履歴のページを選び直してください。") from exc
        records = []
        for name, row in raw:
            try:
                if (name != prefix + str(UUID(row["operationId"])) + ".json" or row["library"] != lib.id or row["bu"] != lib.bu
                        or row["action"] not in {"replace", "delete"} or row["state"] not in {"completed", "running", "failed", "reviewing_metadata", "restored"}
                        or not (0 <= row["completedCount"] + row["failedCount"] <= row["fileCount"] <= MAX_FILES)):
                    raise ValueError("history scope")
                records.append({k: row[k] for k in ("operationId", "bu", "library", "action", "state", "updatedAt",
                                                    "fileCount", "completedCount", "failedCount", "retryable")})
            except (ValueError, TypeError, KeyError) as exc:
                raise UploadIssue(409, "受付履歴の表示内容を確認できません。") from exc
        return {"operations": records, "nextPageToken": next_token}

    @staticmethod
    def selected(record, file_id):
        match = next((row for row in record["files"] if row["fileId"] == str(file_id)), None)
        if not match:
            raise UploadIssue(404, "この受付に対象の資料がありません。")
        return match

    def confirm_metadata(self, lib, actor, operation_id, file_id, expected, *, before_accept=None):
        base = paths(lib, actor)
        with self.connection(lib) as cloud:
            for _ in range(6):
                record, version = self.required(cloud, lib, actor, operation_id)
                row = self.selected(record, file_id)
                if row.get("approved") and row["approved"] == expected:
                    return self.observed(cloud, lib, record), False
                if (row["stage"] != "reviewing_metadata" or row.get("error") or row.get("lease")
                        or review_token(record, row) != expected):
                    raise UploadIssue(409, "比較内容が更新されました。現在の受付を開いてご確認ください。")
                if before_accept:
                    before_accept()
                try:
                    cloud.check_before_promotion(row["frozen"])
                    row.update(approved=expected, stage="promoting")
                except OriginalChanged as exc:
                    row.update(errorKind="original_changed", error=str(exc))
                except DeletionBlocked as exc:
                    row.update(errorKind="delete_blocked", error=str(exc))
                if self.write(cloud, base, record, version):
                    return self.present(record), not bool(row.get("error"))
        raise UploadIssue(409, "受付の進捗が変わりました。最新の内容をご確認ください。")

    def recover(self, lib, actor, operation_id, file_id, *, action, token, batch_id=None, upload_file_id=None,
                before_accept=None):
        base = paths(lib, actor)
        request_key = digest([token, action, str(batch_id), str(upload_file_id)])
        with self.connection(lib) as cloud:
            for _ in range(6):
                record, version = self.required(cloud, lib, actor, operation_id)
                row = self.selected(record, file_id)
                if row.get("lastRecoveryRequest") == request_key:
                    return self.observed(cloud, lib, record), False
                if before_accept:
                    before_accept()
                self.apply_projected_failure(cloud, row)
                archived = self.restored_status(cloud, lib, row)
                if archived in {"awaiting_restore", "verifying_restoration", "review"}:
                    if (archived == "review" or candidate_delete_observe_only(row) or action != "restore"
                            or row.get("lease") or token != recovery_token(record, row)):
                        raise UploadIssue(409, "復元の状況が変わりました。元の受付でご確認ください。")
                    # Retain restoredOld as the only generation eligible for
                    # cleanup. A later upload must never be reverted.
                    row.update(stage="awaiting_restore", lastRecoveryRequest=request_key)
                    if self.write(cloud, base, record, version):
                        return self.present(record), True
                    continue
                restore_after_import = (action == "restore" and row.get("frozen") and row.get("uploaded")
                                        and (row.get("attemptToken") or row.get("operation") or row.get("uncertain")
                                             or row.get("errorKind") == "parse_failure")
                                        and (not row.get("importTerminal") or row.get("holdingSources") or row.get("lease")))
                if ((row.get("lease") and not (restore_after_import and row["stage"] in IMPORT_OBSERVATION_STAGES))
                        or action not in recovery_actions(row)
                        or token != recovery_token(record, row)):
                    raise UploadIssue(409, "受付の状況が変わりました。最新の内容を確認してください。")
                if restore_after_import:
                    # Accept the user's decision while the importer still owns
                    # the lease. Only the worker that later proves it finished
                    # may begin restoring the original.
                    row.update(stage="awaiting_restore", lastRecoveryRequest=request_key)
                    row.pop("error", None)
                    row.pop("errorKind", None)
                    if self.write(cloud, base, record, version):
                        return self.present(record), True
                    continue
                if action == "reselect" and row["stage"] == "restored":
                    fresh = cloud.reselect(row["restoredOld"])
                    if not cloud.retained_visible(fresh):
                        raise UploadIssue(409, "現在の原本と文書IDを検索結果で確認できません。時間をおいて再確認してください。")
                    if fresh == row["restoredOld"]:
                        return self.observed(cloud, lib, record), False
                    row.update(restoredOld=fresh, keptCurrentOriginal=True, lastRecoveryRequest=request_key)
                    if self.write(cloud, base, record, version):
                        return self.observed(cloud, lib, record), False  # The next action is an operator upload.
                    continue
                if action == "retain":
                    row["stage"] = "verifying_retained_original"
                elif action == "restore":
                    frozen = row.get("frozen")
                    if frozen and cloud._old_document(row["old"]) is None:
                        raise UploadIssue(409, "旧版の文書IDを確認できません。元の処理の進捗をご確認ください。")
                    row["stage"] = "restoring_source"
                else:
                    if action == "correct":
                        fresh = cloud.reselect(row["restoredOld"])
                        if fresh != row["restoredOld"]:
                            raise UploadIssue(409, "復元後に原本が変更されました。資料の現在の状態を確認してください。")
                        uploaded = self.corrected_upload(cloud, lib, actor, batch_id, upload_file_id)
                        if uploaded["sha256"] == row.get("unreadableSha256"):
                            raise UploadIssue(409, "解析に失敗したファイルと同じ内容です。修正したファイルを選んでください。")
                        if (uploaded["old"] != fresh or destination(uploaded["targetPath"], fresh) !=
                                destination(row["uploaded"]["targetPath"], fresh)):
                            raise UploadIssue(409, "修正版は同じ原本とファイル名を指定してください。")
                        if (candidate_delete_observe_only(row) and row.get("frozen")
                                and uploaded["sha256"] == row["uploaded"]["sha256"]):
                            raise UploadIssue(409, "取り消し対象の文書IDと同じになります。内容を修正したファイルを選んでください。")
                        claim_workflow(cloud.storage, lib, actor, batch_id, f"correction:{operation_id}:{file_id}")
                        row.update(correctedBatch=str(batch_id), correctedFile=str(upload_file_id))
                    else:
                        fresh = cloud.reselect(row["old"], row.get("frozen"))
                        uploaded = row["uploaded"]
                    row["old"] = fresh
                    row["uploaded"] = {**uploaded, "old": fresh,
                                       "uploadBatchId": uploaded.get("uploadBatchId") or str(operation_id)}
                    row.update(stage="queued", attemptId=str(uuid4()))
                    for key in ("frozen", "approved", "restoredOld", "keptCurrentOriginal",
                                "candidateCleanupVersion", "candidateDeleteDispatchToken"):
                        row.pop(key, None)
                    for key in ("attemptToken", "installedGeneration", "oldSearchCursor", "newSearchCursor"):
                        row.pop(key, None)
                for key in ("error", "errorKind", "since", "uncertain", "resubmitOnRetry"):
                    row.pop(key, None)
                if action != "restore":
                    for key in ("operation", "importTerminal", "importResult"):
                        row.pop(key, None)
                row["lastRecoveryRequest"] = request_key
                if self.write(cloud, base, record, version):
                    return self.present(record), True
        raise UploadIssue(409, "別の操作で受付が更新されました。最新の状態をご確認ください。")

    def restore_step(self, cloud, entry, persist):
        # A cancelled delete leaves the currently existing original entirely alone.
        frozen = entry.get("frozen") if entry.get("uploaded") else None
        known_attempt = any(entry.get(k) for k in ("attemptToken", "operation", "uncertain"))
        legacy_untracked = bool(frozen and frozen.get("approvalFormat") != 2 and not known_attempt
                                and not entry.get("importTerminal"))
        if legacy_untracked and not cloud.untracked_restore_safe(frozen):
            if entry["stage"] != "awaiting_restore":
                self.move(entry, "awaiting_restore")
            self.waiting(entry, "以前の取り込みの終了を確認しています。現在の原本を保持しています。")
            return
        if entry["stage"] == "awaiting_restore":
            if not entry.get("importTerminal") and not legacy_untracked and (not entry.get("restoredOld") or known_attempt):
                outcome, _ = cloud.previous_submission(frozen, entry)
                if outcome == "pending":
                    return
                if outcome == "unknown":
                    # A hit may appear before the provider has finished. Require
                    # a matching candidate AND a complete idle operation list.
                    if not cloud.candidate_present(frozen["newRow"]) or not cloud.import_quiescent():
                        self.waiting(entry, "取り込みの終了を確認できません。原本を保持しています。管理者に処理履歴をご確認ください。")
                        return
                if entry.get("operation") or entry.get("attemptToken"):
                    entry["importTerminal"] = True
                if not persist():
                    return
            self.release_inputs(cloud, frozen, entry)
            if cloud._old_document(entry["old"]) is None:
                raise VersionConflict("旧版の文書IDを確認できません。元の処理の進捗をご確認ください。")
            entry.pop("uncertain", None)
            self.move(entry, "removing_candidate" if entry.get("restoredOld") else "restoring_source")
        elif entry["stage"] == "restoring_source":
            if frozen:
                restored, preserved = cloud.restore_source(frozen, old_cursor=entry.setdefault("oldSearchCursor", {}))
                if not entry.get("restoredOld"):
                    # Saved with the original's generation, before this worker
                    # can run the first cleanup step. Never upgrade a receipt
                    # which may already have removed the candidate.
                    entry["candidateCleanupVersion"] = 1
            else:
                restored = cloud.reselect(entry["old"])
                preserved = restored != entry["old"]
            entry.update(restoredOld=restored, keptCurrentOriginal=preserved)
            self.move(entry, "removing_candidate" if frozen else "verifying_restoration")
        elif entry["stage"] == "removing_candidate":
            if not entry.get("restoredOld"):
                raise DeletionBlocked("復元した旧版の記録を確認できません。新版を保持して管理者に確認を依頼してください。")
            remove = partial(cloud.remove_candidate, frozen, entry["restoredOld"], entry["keptCurrentOriginal"],
                             observe_only=candidate_delete_observe_only(entry),
                             legacy_index_first=entry.get("candidateCleanupVersion") != 1,
                             old_cursor=entry.setdefault("oldSearchCursor", {}),
                             new_cursor=entry.setdefault("newSearchCursor", {}))
            if self.delete_index_once(entry, persist, "candidateDeleteDispatchToken", "removing_candidate", remove):
                self.move(entry, "verifying_restoration")
            else:
                self.waiting(entry, "新版の検索登録が取り消されたか確認中です。削除要求は再送しません。")
        else:
            restored = entry["restoredOld"]
            old_cursor = entry.setdefault("oldSearchCursor", {})
            visible = (cloud.restoration_visible(frozen, restored, entry["keptCurrentOriginal"],
                                                  entry.setdefault("newSearchCursor", {}), old_cursor) if frozen else
                       cloud.retained_visible(restored, old_cursor))
            if visible:
                self.move(entry, "restored")
            elif frozen and not candidate_delete_observe_only(entry) and cloud.candidate_present(frozen["newRow"]):
                # A late import became visible after cleanup found no candidate.
                # This receipt proves no previous DELETE, so recheck the whole
                # target through the normal guarded cleanup step.
                self.move(entry, "removing_candidate")
            else:
                self.waiting(entry, "旧版の文書IDが検索でき、新版が検索から消えるのを確認中です。")

    def retry_once(self, lib, actor, operation_id):
        base = paths(lib, actor)
        with self.connection(lib) as cloud:
            for _ in range(6):
                record, version = self.required(cloud, lib, actor, operation_id)
                for row in record["files"]:
                    if can_retry(row):
                        self.apply_projected_failure(cloud, row)
                if not summary(record)["retryable"]:
                    return self.observed(cloud, lib, record), False
                for row in filter(can_retry, record["files"]):
                    if row["stage"] not in REPAIR_STAGES and row.get("errorKind") == "import_rejected":
                        # The provider proved this attempt terminal. A corrected
                        # retry gets a fresh gate; an unacknowledged send never does.
                        self.release_inputs(cloud, row["frozen"], row)
                        for field in ("attemptToken", "operation", "uncertain", "importTerminal", "importResult"):
                            row.pop(field, None)
                        row["stage"] = "submitting"
                    row.pop("error")
                    row.pop("errorKind", None)
                    row.pop("since", None)
                    if row.pop("resubmitOnRetry", False) and row["stage"] not in REPAIR_STAGES:
                        row.update(uncertain=True, stage="submitting")
                if self.write(cloud, base, record, version):
                    return self.present(record), True
        raise UploadIssue(503, "再試行の受付を確認できません。同じ画面から再度お試しください。")

    def take_reservation(self, cloud, lib, key, marker, *, renew=False):
        for _ in range(4):
            previous, version = cloud.storage.receipt(key)
            if previous == marker:
                # A concurrent claimant may have read a failed freeze. Renew its
                # generation before a retry or restoration can touch this path.
                if not renew or cloud.storage.save_receipt(key, marker, version, {}):
                    return
                continue
            if previous is not None and previous != {"available": True}:
                try:
                    if "uploadBatch" in previous:
                        free = MaterialUploadBatches.can_release_upload(cloud.storage, lib, key, previous)
                    elif "uploadRegistration" in previous:
                        from app.services.material_registrations import RegistrationContext, upload_path_released
                        ctx = RegistrationContext(lib, StoredOwner(previous["owner"]), UUID(previous["uploadRegistration"]), cloud)
                        registration, _ = ctx.read()
                        item = ctx.items[previous["fileId"]]
                        if ctx.mode != "add" or path_reservation(lib, item["targetPath"]) != key:
                            raise ValueError("wrong upload registration resource")
                        free = upload_path_released(registration, previous["fileId"])
                    elif "existingBatch" in previous:
                        from app.services.existing_material_registrations import released_existing_path
                        free = released_existing_path(cloud.storage, lib, key, previous)
                    elif "registrationBatch" in previous:
                        from app.services.material_registrations import RegistrationContext
                        ctx = RegistrationContext(lib, StoredOwner(previous["owner"]), UUID(previous["registrationBatch"]), cloud)
                        registration, _ = ctx.read()
                        item = ctx.items[previous["fileId"]]
                        if ctx.mode != "replace" or path_reservation(lib, item["targetPath"]) != key:
                            raise ValueError("wrong legacy registration resource")
                        free = registration["entries"][previous["fileId"]]["status"] in {"prepared", "verified"}
                    else:
                        owner = StoredOwner(previous["owner"])
                        other, _ = self.required(cloud, lib, owner, UUID(previous["operationId"]))
                        row = self.selected(other, UUID(previous["fileId"]))
                        retired_attempt = previous.get("attemptId") != row.get("attemptId")
                        if not retired_attempt and key not in locked_resources(lib, row):
                            raise ValueError("wrong reserved resource")
                        same_row = all(marker.get(k) == previous[k] for k in ("owner", "operationId", "fileId"))
                        # Freezing only snapshots originals. Its partial reservations
                        # may be reclaimed after the winning worker commits failure.
                        failed_freeze = row["stage"] == "freezing" and row_status(row) == "failed"
                        free = retired_attempt or same_row or failed_freeze or row_status(row) in {"completed", "restored"}
                except (ValueError, TypeError, KeyError) as exc:
                    raise VersionConflict("前の受付との照合ができません。管理者に確認してください。") from exc
                if not free:
                    raise MaterialPathConflict("この保存先は別の受付で処理中です。完了後に再試行してください。")
            if cloud.storage.save_receipt(key, marker, version, {}):
                return
        raise UploadIssue(503, "別の処理と重なりました。少し時間をおいて再試行してください。")

    def reserve(self, cloud, lib, actor, record, entry):
        owner = paths(lib, actor).rsplit("/", 1)[1]
        marker = {"owner": owner, "operationId": record["operationId"], "fileId": entry["fileId"]}
        if entry.get("attemptId"):
            marker["attemptId"] = entry["attemptId"]
        renew = entry["stage"] in {"freezing", "restoring_source"}
        for key in locked_resources(lib, entry, citations=entry["stage"] not in REPAIR_STAGES):
            self.take_reservation(cloud, lib, key, marker, renew=renew)

    def release(self, cloud, lib, actor, record, entry):
        marker = {"owner": paths(lib, actor).rsplit("/", 1)[1], "operationId": record["operationId"], "fileId": entry["fileId"]}
        if entry.get("attemptId"):
            marker["attemptId"] = entry["attemptId"]
        for key in locked_resources(lib, entry):
            current, version = cloud.storage.receipt(key)
            if current == marker:
                cloud.storage.save_receipt(key, {"available": True}, version, {})
        if record.get("action") == "delete":
            from app.repositories.material_directory_requests import retire_deletion
            retire_deletion(cloud.storage, lib, marker["owner"], record["operationId"], entry["old"])

    @staticmethod
    def index_deletions(cloud, lib, base, record):
        from app.repositories.material_directory_requests import index_deletion
        for entry in record["files"]:
            if row_status(entry) not in {"restored", "completed"}:
                index_deletion(cloud.storage, lib, base.rsplit("/", 1)[1], record["operationId"], entry["old"])
        record["deleteDirectoryVersion"] = 1

    def advance_owner(self, lib, owner_digest, operation_id, retry=False, *, worker=None):
        return self.advance(lib, StoredOwner(owner_digest), operation_id, retry=retry, worker=worker)

    def advance(self, lib, actor, operation_id, retry=False, *, worker=None):
        if retry:
            self.retry_once(lib, actor, operation_id)
        base = paths(lib, actor)
        with self.connection(lib) as cloud:
            record, version = self.required(cloud, lib, actor, operation_id)
            if summary(record)["state"] != "running":
                return self.present(record)
            require_dispatch_worker(record, worker)
            if record["action"] == "delete" and not record.get("deleteDirectoryVersion"):
                self.index_deletions(cloud, lib, base, record)
            entries = record["files"]
            now = self.clock()
            start = record.get("cursor", 0) % len(entries)
            order = [(start + i) % len(entries) for i in range(len(entries))]
            idx = next((i for i in order if row_status(entries[i]) in {"pending", "running"}
                        and entries[i].get("leaseUntil", 0) <= now), None)
            if idx is None:
                return self.present(record)
            entry = entries[idx]
            acquired_stage = entry["stage"]
            token = str(uuid4())
            if entry["stage"] == "queued":
                entry["stage"] = "freezing"
            entry.update(lease=token, leaseUntil=now + LEASE_SECONDS)
            record["cursor"] = (idx + 1) % len(entries)
            if not self.write(cloud, base, record, version):
                return self.get(lib, actor, operation_id)

            settlements = {}

            def update(*, release):
                # Other workers may progress different rows. Merge only our leased row.
                for _ in range(8):
                    current, generation = self.required(cloud, lib, actor, operation_id)
                    require_dispatch_worker(current, worker)
                    if current["files"][idx].get("lease") != token:
                        return current, False
                    pending = current["files"][idx]
                    if acquired_stage in IMPORT_OBSERVATION_STAGES and pending["stage"] == "awaiting_restore":
                        if not release:
                            # A not-yet-sent request must stop here.
                            return current, False
                        # Preserve only the in-flight importer's receipt. Its
                        # next stage must not overwrite the requested recovery.
                        for key in ("attemptToken", "operation", "importTerminal", "importResult"):
                            if key in entry:
                                pending[key] = entry[key]
                        pending.pop("lease", None)
                        pending.pop("leaseUntil", None)
                        if self.write(cloud, base, current, generation):
                            return current, True
                        continue
                    if release:
                        entry.pop("lease", None)
                        entry.pop("leaseUntil", None)
                    current["files"][idx] = entry
                    if release and settlements and entry["stage"] in {"completed", "restored"} and not entry.get("error"):
                        current.setdefault("settledEditions", {}).update(settlements)
                    if self.write(cloud, base, current, generation):
                        return current, True
                raise UploadIssue(503, "進捗は保存されています。少し時間をおいてご確認ください。")

            try:
                self.reserve(cloud, lib, actor, record, entry)
                self.step(cloud, base, record, entry, lambda: update(release=False)[1])
                if entry["stage"] in {"completed", "restored"}:
                    # The locator only becomes evidence when the terminal journal row commits.
                    try:
                        settlements = record_retirement(cloud.storage, lib, record, entry, base.rsplit("/", 1)[1])
                    except (VersionConflict, *CLOUD_ERRORS):
                        entry["stage"] = acquired_stage
                        raise
            except SearchObservationPending:
                # Save this file's continuation and rotate to its siblings.
                pass
            except DocumentParseFailure as exc:
                self.mark_parse_failure(entry, str(exc))
            except ImportRejected as exc:
                entry.pop("uncertain", None)
                entry.update(stage="submitting", errorKind="import_rejected", error=str(exc) or "新版の登録に失敗しました。")
            except OriginalChanged as exc:
                entry["error"] = str(exc)
                entry["errorKind"] = "original_changed"
                staged = (entry.get("frozen") or {}).get("staged")
                same_name = staged and staged["targetPath"] == entry["old"]["path"]
                if same_name and entry["stage"] in {"removing_old_source", "verifying_absence"}:
                    entry["errorKind"] = "delete_conflict"
                elif entry["stage"] in {"removing_old_source", "verifying_absence"}:
                    entry["errorKind"] = "retained_source"
                elif entry["stage"] in {"removing_old_document", "deleting_document"}:
                    try:
                        if cloud._old_document(entry["old"]) is None:
                            entry["errorKind"] = "retained_source"
                    except (VersionConflict, *CLOUD_ERRORS):
                        entry["errorKind"] = "delete_conflict" if record["action"] == "delete" else "original_changed"
            except SourceDeleteUnconfirmed as exc:
                entry.update(error=str(exc), errorKind="source_delete_unconfirmed")
            except DeletionBlocked as exc:
                entry.update(error=str(exc), errorKind="delete_conflict" if entry["stage"] in {
                    "deleting_document", "verifying_absence", "removing_candidate", "verifying_restoration"} else "delete_blocked")
            except IndexDeleteRejected as exc:
                entry["error"] = str(exc)
            except MaterialPathConflict as exc:
                entry["error"] = str(exc)
                if entry["stage"] in {"freezing", "promoting"}:
                    entry["errorKind"] = "path_conflict"
            except (VersionConflict, UploadIssue) as exc:
                entry["error"] = str(exc)
            except CLOUD_ERRORS:
                if not (entry.get("uncertain") or entry.get("candidateDeleteDispatchToken")
                        or entry["stage"] in {"awaiting_import", "verifying_new", "verifying_absence",
                                                                     "verifying_restoration", "verifying_retained_original"}):
                    entry["error"] = "原本または検索登録の状況を確認できません。同じ受付から再試行してください。"
            saved, won = update(release=True)
            if won and entry["stage"] in {"completed", "restored"}:
                # The committed terminal receipt also allows lazy reclamation if
                # this process stops before releasing the marker.
                self.release(cloud, lib, actor, record, entry)
            return self.present(saved)

    def waiting(self, entry, message):
        since = entry.setdefault("since", self.clock())
        if self.clock() - since >= OBSERVATION_SECONDS:
            entry["error"] = message
            return False
        return True

    @staticmethod
    def move(entry, stage):
        entry["stage"] = stage
        entry.pop("since", None)

    def delete_index_once(self, entry, persist, token_field, observing_stage, delete):
        sending_stage = entry["stage"]
        intent = None

        def record_intent():
            nonlocal intent
            # Vertex DELETE has no conditional generation or idempotency key.
            # Persist the observe-only continuation under the file lease first.
            if entry.get(token_field):
                return False
            intent = entry[token_field] = str(uuid4())
            self.move(entry, observing_stage)
            return persist()

        def not_sent():
            # Called only after a local check failed before the provider call,
            # or after an explicit provider rejection. A lost response keeps
            # the intent even after the lease expires.
            if intent and entry.get(token_field) == intent:
                entry.pop(token_field)
                self.move(entry, sending_stage)

        try:
            return delete(before_delete=record_intent, on_unsent=not_sent)
        except IndexDeleteRejected:
            not_sent()
            raise

    def step(self, cloud, base, record, entry, persist):
        stage = entry["stage"]
        replace = record["action"] == "replace"
        if stage in {"queued", "freezing"}:
            frozen = cloud.freeze(entry["old"], entry["uploaded"], base, record["operationId"], entry.get("attemptId", entry["fileId"]))
            cloud.assert_bound(frozen, entry["old"], entry["uploaded"], base, record["operationId"], entry.get("attemptId", entry["fileId"]))
            if not replace and entry.get("deleteApproval") and frozen.get("deleteApproval") != entry["deleteApproval"]:
                raise DeletionBlocked("選択後に原本または文書情報が更新されました。資料を選び直してください。")
            entry["frozen"] = frozen
            self.move(entry, "reviewing_metadata" if replace else "deleting_source")
            return
        if stage in REPAIR_STAGES:
            self.restore_step(cloud, entry, persist)
            return
        frozen = entry["frozen"]
        if replace and (not frozen.get("metadataReview") or entry.get("approved") != review_token(record, entry)):
            # An old in-flight receipt has no proof of what the operator reviewed.
            # Do not withdraw its candidate until an acknowledged import is terminal.
            if stage == "awaiting_import" and cloud.operation(entry["operation"]) != "done":
                self.waiting(entry, "以前の登録処理を確認しています。")
                return
            if entry.get("uncertain"):
                # Unknown requests may still apply after a search hit has appeared.
                self.waiting(entry, "以前の登録処理の終了を確認できません。管理者に処理履歴をご確認ください。")
                return
            entry.update(errorKind="legacy_approval", error="メタデータを未確認の旧受付です。旧版を保持して確認し直してください。")
            return
        if stage == "verifying_retained_original":
            if cloud.retained_after_delete(frozen, entry.setdefault("newSearchCursor", {}), entry.setdefault("oldSearchCursor", {})):
                entry["keptConcurrentSource"] = True
                self.move(entry, "completed")
            else:
                self.waiting(entry, "更新後の原本を保持したまま、文書IDと検索結果を確認しています。")
            return
        if stage == "promoting":
            entry["installedGeneration"] = cloud.promote(frozen)
            self.move(entry, "submitting")
            return
        if stage in {"submitting", "awaiting_import"}:
            self.import_step(cloud, frozen, entry, persist)
            return
        successor = {"successor_cursor": entry.setdefault("newSearchCursor", {})} if replace else {}
        if replace and stage in {"verifying_new", "verifying_absence"} and not cloud.new_visible(frozen, successor["successor_cursor"]):
            self.waiting(entry, "新版の文書IDを検索結果で確認できません。元の受付から再確認してください。")
            return
        if stage == "verifying_new":
            self.move(entry, "deleting_source")
        elif stage in {"deleting_source", "removing_old_document", "removing_old_source"}:
            # Both older index-first stages may have already sent DELETE. Only
            # observe the old ID, and retire its source once absence is proven.
            legacy = stage != "deleting_source"
            if cloud.delete_approved_source(frozen, legacy_index_first=legacy, require_index_absent=legacy, **successor) is False:
                message = ("旧受付の文書ID削除が完了したか確認できません。削除要求は再送しません。元の受付から再確認してください。"
                           if legacy else "原本の削除結果を確認しています。削除要求は再送しません。時間をおいてこの受付をご確認ください。")
                self.waiting(entry, message)
            else:
                self.move(entry, "verifying_absence" if legacy else "deleting_document")
        elif stage == "deleting_document":
            remove = partial(cloud.delete_document_after_source, frozen, **successor)
            self.delete_index_once(entry, persist, "deleteDispatchToken", "verifying_absence", remove)
            self.move(entry, "verifying_absence")
        elif stage == "verifying_absence":
            if cloud.old_absent(frozen, entry.setdefault("oldSearchCursor", {})):
                self.move(entry, "completed")
            else:
                self.waiting(entry, "削除結果を確定できません。元の受付で文書IDと検索結果を再確認してください。削除要求は再送しません。")

    @staticmethod
    def release_inputs(cloud, frozen, entry):
        if entry.get("holdingSources"):
            cloud.release_inputs(frozen, entry["attemptToken"])
            entry.pop("holdingSources")

    def import_step(self, cloud, frozen, entry, persist):
        def send(token):
            try:
                # Persist ownership before any PATCH. This also upgrades an old,
                # provably unsent gate without sending an unprotected manifest.
                cloud.prepare_inputs(frozen, token)
                entry["holdingSources"] = True
                if not persist():
                    return
                cloud.protect_inputs(frozen, token)
                if not persist():
                    return
                operation = cloud.submit(frozen, token)
            except ImportAlreadyClaimed:
                return  # A CAS loser never issued a POST and must observe the winner.
            except ImportRejected:
                entry.update(importTerminal=True, importResult={"state": "failed"})
                if not persist():
                    return
                self.release_inputs(cloud, frozen, entry)
                raise
            except VersionConflict as exc:
                # Fence a delayed sender against this exact token before unlocking
                # a partially acquired pair. A submitted attempt keeps its holds.
                outcome, _ = cloud.previous_submission(frozen, entry)
                if outcome == "failed":
                    entry.update(importTerminal=True, importResult={"state": "failed"})
                    if not persist():
                        return
                    self.release_inputs(cloud, frozen, entry)
                    entry.pop("uncertain", None)
                raise OriginalChanged(str(exc)) from exc
            entry["operation"] = operation
            entry.pop("uncertain", None)
            self.move(entry, "awaiting_import")

        if entry.get("uncertain") or entry.get("operation") or entry.get("attemptToken"):
            token = entry.get("attemptToken")
            if entry.get("uncertain") and token and not entry.get("operation") and cloud.dispatch_ready(frozen, token):
                # The process stopped after persisting the intent, before the
                # POST. submit will acquire this same token by conditional write.
                send(token)
                return
            result = entry.get("importResult")
            outcome, detail = ((result["state"], result.get("diagnostic")) if result
                               else cloud.previous_submission(frozen, entry))
            if outcome in {"failed", "succeeded"}:
                entry.update(importTerminal=True, importResult={"state": outcome, "diagnostic": detail})
                if entry.get("holdingSources"):
                    if not persist():
                        return
                    self.release_inputs(cloud, frozen, entry)
            reason = cloud.parsed_failure(frozen, detail if outcome == "failed" else None)
            if reason:
                raise DocumentParseFailure(reason)
            if outcome == "failed":
                raise ImportRejected("新版をRAG検索に登録できませんでした。" + import_guidance((detail or {}).get("category")))
            if outcome == "succeeded":
                entry.pop("uncertain", None)
                self.move(entry, "verifying_new")
            elif (outcome == "unknown" and cloud.new_visible(frozen, entry.setdefault("newSearchCursor", {}))
                  and cloud.import_quiescent()):
                # An expired or lost acknowledgement cannot trigger a resend.
                # The frozen candidate was absent when accepted and is now
                # present under its exact metadata, generation and search ID.
                entry.pop("uncertain", None)
                if token or entry.get("operation"):
                    entry.update(importTerminal=True, importResult={"state": "succeeded"})
                if not persist():
                    return
                self.release_inputs(cloud, frozen, entry)
                self.move(entry, "verifying_new")
            elif outcome == "unknown" and not self.waiting(
                entry, "取り込み結果を確認できません。原本と登録内容は保持されています。この受付から結果を再確認してください。"
            ):
                entry["errorKind"] = "manual_confirmation_required"
            return
        if cloud.candidate_present(frozen["newRow"]):
            if cloud.import_quiescent():
                self.move(entry, "verifying_new")
            return
        token = str(uuid4())
        cloud.prepare_submission(frozen, token)
        entry.update(attemptToken=token, uncertain=True)
        if not persist():
            return
        send(token)
