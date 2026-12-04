"""Durable, per-file receipts for confirmed document replacement and deletion."""
from contextlib import contextmanager
from math import isfinite
from time import time
from typing import Literal
from unicodedata import normalize
from uuid import UUID, uuid4

from pydantic import Field, StrictBool, ValidationError, model_validator

from app.domain.material_paths import MaterialPathConflict, citation_paths, comparison_path, destination, path_reservation
from app.domain.rag_versions import VersionConflict, digest
from app.repositories.material_catalog import CLOUD_ERRORS, authenticated_session, business_file
from app.repositories.material_registration import ImportRejected
from app.repositories.material_mutations import MutationCloud, OriginalChanged
from app.services.material_dispatch import DispatchReceipts, dispatch_view, require_dispatch_worker, validate_dispatch
from app.services.material_upload_batches import (
    MAX_FILES, MaterialUploadBatches, OldObject, StoredOwner, StrictRequest, UploadIssue, claim_workflow, paths, timestamp,
)

LEASE_SECONDS = 600
OBSERVATION_SECONDS = 900
STAGES = {"queued", "freezing", "promoting", "submitting", "awaiting_import", "verifying_new",
          "removing_old_document", "removing_old_source", "verifying_absence", "completed"}
REPAIR_STAGES = {"restoring_source", "removing_candidate", "verifying_restoration"}
DELETE_STAGES = STAGES - {"promoting", "submitting", "awaiting_import", "verifying_new"}

STAGES |= REPAIR_STAGES | {"reviewing_metadata", "restored"}
DELETE_STAGES |= {"restoring_source", "verifying_restoration", "restored", "verifying_retained_original"}
STAGES.add("verifying_retained_original")


class MutationItem(StrictRequest):
    fileId: UUID
    old: OldObject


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
    return bool(row.get("error")) and row.get("errorKind") not in {"original_changed", "legacy_approval", "retained_source"}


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
    return digest([record["binding"], row["fileId"], row.get("attemptId"), frozen["oldDigest"],
                   frozen["old"]["generation"], frozen.get("oldMetageneration"), frozen["staged"]["generation"],
                   frozen["metadataReview"]["digest"], frozen["newRow"]])


def recovery_actions(row):
    if row.get("uncertain"):
        return []
    if row.get("errorKind") == "path_conflict" and row.get("uploaded"):
        return ["restore"]
    if row.get("errorKind") == "retained_source":
        return ["retain"]
    if not row.get("uploaded"):
        if row.get("errorKind") == "original_changed" and row["stage"] in {"freezing", "removing_old_document"}:
            return ["restore"]
        return []
    if row["stage"] == "restored":
        return ["correct", "reselect"]
    if row["stage"] == "reviewing_metadata" and not row.get("errorKind"):
        return ["restore"]
    if row.get("errorKind") in {"original_changed", "legacy_approval"}:
        return ["reselect", "restore"] if row["stage"] in {"freezing", "reviewing_metadata", "promoting"} else ["restore"]
    return ["restore"] if row.get("errorKind") == "import_rejected" else []


def recovery_token(record, row):
    return digest([record["binding"], row["fileId"], row.get("attemptId"), row["old"], row["stage"],
                   row.get("errorKind"), row.get("restoredOld"), row.get("frozen", {}).get("oldDigest")])


def public(record, now=None):
    def present(row):
        data = {"fileId": row["fileId"], "path": row["old"]["path"], "oldDocumentId": row["old"]["docId"],
                "stage": row["stage"], "status": row_status(row), "error": row.get("error", "")}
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
            for expected, entry in zip(rows, record["files"], strict=True):
                if "attemptId" in entry:
                    UUID(entry["attemptId"])
                    self.validate_attempt(cloud, lib, actor, plan, expected, entry)
                if (any(expected[k] != entry[k] for k in ("fileId", "old", "uploaded"))
                        or entry["stage"] not in stages or not isinstance(entry.get("error", ""), str)):
                    raise ValueError("file binding")
                if "frozen" in entry:
                    cloud.assert_bound(entry["frozen"], entry["old"], entry["uploaded"], base, key, entry.get("attemptId", entry["fileId"]))
                elif entry["stage"] not in {"queued", "freezing", "restoring_source", "verifying_restoration", "restored"}:
                    raise ValueError("missing frozen plan")
                if "operation" in entry and not isinstance(entry["operation"], str):
                    raise ValueError("operation name")
                if "lease" in entry:
                    UUID(entry["lease"])
                    if not isfinite(entry["leaseUntil"]):
                        raise ValueError("invalid lease")
                if "since" in entry and not isfinite(entry["since"]):
                    raise ValueError("invalid timer")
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
        if overview["state"] != "running":
            record.pop("dispatch", None)
        return cloud.storage.save_receipt(receipt_path(base, record["operationId"]), record, version, overview)

    def create(self, lib, actor, plan, *, before_accept=None):
        base = paths(lib, actor)
        operation_id = str(plan.operationId)
        data = plan.model_dump(mode="json")
        with self.connection(lib) as cloud:
            for _ in range(5):
                existing, generation = self.read(cloud, lib, actor, operation_id)
                if existing:
                    if existing["plan"] != data:
                        raise UploadIssue(409, "この受付番号は別の資料に使用されています。")
                    return self.present(existing), False
                rows = self.inputs(cloud, lib, actor, plan)
                if before_accept:
                    before_accept()
                if plan.action == "replace":
                    previous, _ = cloud.storage.receipt(f"{base}/registrations/{operation_id}.json")
                    if previous is not None:
                        raise UploadIssue(409, "この資料はすでに検索登録の受付があります。元の受付で結果をご確認ください。")
                    claim_workflow(cloud.storage, lib, actor, operation_id, "mutation")
                record = {"operationId": operation_id, "library": lib.id, "bu": lib.bu, "action": plan.action,
                          "binding": digest([base, data]), "plan": data, "files": rows}
                if self.write(cloud, base, record, generation):
                    return self.present(record), True
        raise UploadIssue(503, "受付の保存が混み合っています。同じ受付から再試行してください。")

    def required(self, cloud, lib, actor, operation_id):
        record, version = self.read(cloud, lib, actor, operation_id)
        if record is None:
            raise UploadIssue(404, "この資料庫に該当する受付がありません。")
        return record, version

    def get(self, lib, actor, operation_id):
        with self.connection(lib) as cloud:
            return self.present(self.required(cloud, lib, actor, operation_id)[0])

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

    def confirm_metadata(self, lib, actor, operation_id, file_id, expected):
        base = paths(lib, actor)
        with self.connection(lib) as cloud:
            for _ in range(6):
                record, version = self.required(cloud, lib, actor, operation_id)
                row = self.selected(record, file_id)
                if row.get("approved") and row["approved"] == expected:
                    return self.present(record), False
                if (row["stage"] != "reviewing_metadata" or row.get("error") or row.get("lease")
                        or review_token(record, row) != expected):
                    raise UploadIssue(409, "比較内容が更新されました。現在の受付を開いてご確認ください。")
                try:
                    cloud.check_before_promotion(row["frozen"])
                    row.update(approved=expected, stage="promoting")
                except OriginalChanged as exc:
                    row.update(errorKind="original_changed", error=str(exc))
                if self.write(cloud, base, record, version):
                    return self.present(record), not bool(row.get("error"))
        raise UploadIssue(409, "受付の進捗が変わりました。最新の内容をご確認ください。")

    def recover(self, lib, actor, operation_id, file_id, *, action, token, batch_id=None, upload_file_id=None):
        base = paths(lib, actor)
        request_key = digest([token, action, str(batch_id), str(upload_file_id)])
        with self.connection(lib) as cloud:
            for _ in range(6):
                record, version = self.required(cloud, lib, actor, operation_id)
                row = self.selected(record, file_id)
                if row.get("lastRecoveryRequest") == request_key:
                    return self.present(record), False
                if row.get("lease") or action not in recovery_actions(row) or token != recovery_token(record, row):
                    raise UploadIssue(409, "受付の状況が変わりました。最新の内容を確認してください。")
                if action == "reselect" and row["stage"] == "restored":
                    fresh = cloud.reselect(row["restoredOld"])
                    if not cloud.retained_visible(fresh):
                        raise UploadIssue(409, "現在の原本と文書IDを検索結果で確認できません。時間をおいて再確認してください。")
                    if fresh == row["restoredOld"]:
                        return self.present(record), False
                    row.update(restoredOld=fresh, keptCurrentOriginal=True, lastRecoveryRequest=request_key)
                    if self.write(cloud, base, record, version):
                        return self.present(record), False  # The next action is an operator upload.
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
                        if (uploaded["old"] != fresh or destination(uploaded["targetPath"], fresh) !=
                                destination(row["uploaded"]["targetPath"], fresh)):
                            raise UploadIssue(409, "修正版は同じ原本とファイル名を指定してください。")
                        claim_workflow(cloud.storage, lib, actor, batch_id, f"correction:{operation_id}:{file_id}")
                        row.update(correctedBatch=str(batch_id), correctedFile=str(upload_file_id))
                    else:
                        fresh = cloud.reselect(row["old"], row.get("frozen"))
                        uploaded = row["uploaded"]
                    row["old"] = fresh
                    row["uploaded"] = {**uploaded, "old": fresh,
                                       "uploadBatchId": uploaded.get("uploadBatchId") or str(operation_id)}
                    row.update(stage="queued", attemptId=str(uuid4()))
                    for key in ("frozen", "approved", "restoredOld", "keptCurrentOriginal"):
                        row.pop(key, None)
                for key in ("error", "errorKind", "since", "operation", "uncertain", "resubmitOnRetry"):
                    row.pop(key, None)
                row["lastRecoveryRequest"] = request_key
                if self.write(cloud, base, record, version):
                    return self.present(record), True
        raise UploadIssue(409, "別の操作で受付が更新されました。最新の状態をご確認ください。")

    def restore_step(self, cloud, entry):
        # A cancelled delete leaves the currently existing original entirely alone.
        frozen = entry.get("frozen") if entry.get("uploaded") else None
        if entry["stage"] == "restoring_source":
            if frozen:
                restored, preserved = cloud.restore_source(frozen)
            else:
                restored = cloud.reselect(entry["old"])
                preserved = restored != entry["old"]
            entry.update(restoredOld=restored, keptCurrentOriginal=preserved)
            self.move(entry, "removing_candidate" if frozen else "verifying_restoration")
        elif entry["stage"] == "removing_candidate":
            if cloud.remove_candidate(frozen, entry["restoredOld"], entry["keptCurrentOriginal"]):
                self.move(entry, "verifying_restoration")
            else:
                self.waiting(entry, "新版の検索登録の取り消しを確認中です。")
        else:
            restored = entry["restoredOld"]
            visible = (cloud.restoration_visible(frozen, restored, entry["keptCurrentOriginal"]) if frozen else
                       cloud.retained_visible(restored))
            if visible:
                self.move(entry, "restored")
            else:
                self.waiting(entry, "旧版の文書IDが検索でき、新版が検索から消えるのを確認中です。")

    def retry_once(self, lib, actor, operation_id):
        base = paths(lib, actor)
        with self.connection(lib) as cloud:
            for _ in range(6):
                record, version = self.required(cloud, lib, actor, operation_id)
                if not summary(record)["retryable"]:
                    return self.present(record), False
                for row in filter(can_retry, record["files"]):
                    row.pop("error")
                    row.pop("errorKind", None)
                    row.pop("since", None)
                    if row.pop("resubmitOnRetry", False):
                        row.pop("uncertain", None)
                        row["stage"] = "submitting"
                if self.write(cloud, base, record, version):
                    return self.present(record), True
        raise UploadIssue(503, "再試行の受付を確認できません。同じ画面から再度お試しください。")

    def take_reservation(self, cloud, lib, key, marker):
        for _ in range(4):
            previous, version = cloud.storage.receipt(key)
            if previous == marker:
                return
            if previous is not None and previous != {"available": True}:
                try:
                    if "uploadBatch" in previous:
                        free = MaterialUploadBatches.can_release_upload(cloud.storage, lib, key, previous)
                    elif "uploadRegistration" in previous:
                        from app.services.material_registrations import RegistrationContext
                        ctx = RegistrationContext(lib, StoredOwner(previous["owner"]), UUID(previous["uploadRegistration"]), cloud)
                        registration, _ = ctx.read()
                        item = ctx.items[previous["fileId"]]
                        if ctx.mode != "add" or path_reservation(lib, item["targetPath"]) != key:
                            raise ValueError("wrong upload registration resource")
                        free = registration["phase"] == "completed" or (
                            registration["phase"] == "failed" and not registration.get("unknown")
                            and registration["resume"] not in {"submitting", "importing"})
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
                        free = retired_attempt or same_row or row_status(row) in {"completed", "restored"}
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
        for key in locked_resources(lib, entry, citations=entry["stage"] not in REPAIR_STAGES):
            self.take_reservation(cloud, lib, key, marker)

    def release(self, cloud, lib, actor, record, entry):
        marker = {"owner": paths(lib, actor).rsplit("/", 1)[1], "operationId": record["operationId"], "fileId": entry["fileId"]}
        if entry.get("attemptId"):
            marker["attemptId"] = entry["attemptId"]
        for key in locked_resources(lib, entry):
            current, version = cloud.storage.receipt(key)
            if current == marker:
                cloud.storage.save_receipt(key, {"available": True}, version, {})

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
            entries = record["files"]
            now = self.clock()
            start = record.get("cursor", 0) % len(entries)
            order = [(start + i) % len(entries) for i in range(len(entries))]
            idx = next((i for i in order if row_status(entries[i]) in {"pending", "running"}
                        and entries[i].get("leaseUntil", 0) <= now), None)
            if idx is None:
                return self.present(record)
            entry = entries[idx]
            token = str(uuid4())
            if entry["stage"] == "queued":
                entry["stage"] = "freezing"
            entry.update(lease=token, leaseUntil=now + LEASE_SECONDS)
            record["cursor"] = (idx + 1) % len(entries)
            if not self.write(cloud, base, record, version):
                return self.get(lib, actor, operation_id)

            def update(*, release):
                # Other workers may progress different rows. Merge only our leased row.
                for _ in range(8):
                    current, generation = self.required(cloud, lib, actor, operation_id)
                    require_dispatch_worker(current, worker)
                    if current["files"][idx].get("lease") != token:
                        return current, False
                    if release:
                        entry.pop("lease", None)
                        entry.pop("leaseUntil", None)
                    current["files"][idx] = entry
                    if self.write(cloud, base, current, generation):
                        return current, True
                raise UploadIssue(503, "進捗は保存されています。少し時間をおいてご確認ください。")

            try:
                self.reserve(cloud, lib, actor, record, entry)
                self.step(cloud, base, record, entry, lambda: update(release=False)[1])
            except ImportRejected as exc:
                entry.pop("uncertain", None)
                entry.pop("operation", None)
                entry.update(stage="submitting", errorKind="import_rejected", error=str(exc) or "新版の登録に失敗しました。")
            except OriginalChanged as exc:
                entry["error"] = str(exc)
                entry["errorKind"] = "original_changed"
                if entry["stage"] in {"removing_old_source", "verifying_absence"}:
                    entry["errorKind"] = "retained_source"
                elif entry["stage"] == "removing_old_document" and cloud._old_document(entry["old"]) is None:
                    entry["errorKind"] = "retained_source"
            except MaterialPathConflict as exc:
                entry["error"] = str(exc)
                if entry["stage"] in {"freezing", "promoting"}:
                    entry["errorKind"] = "path_conflict"
            except (VersionConflict, UploadIssue) as exc:
                entry["error"] = str(exc)
            except CLOUD_ERRORS:
                if entry["stage"] == "submitting" and entry.get("uncertain"):
                    if not self.waiting(entry, "取り込み結果を確認できません。元の受付から再試行してください。"):
                        entry["resubmitOnRetry"] = True
                else:
                    entry["error"] = "原本または検索登録の状況を確認できません。同じ受付から再試行してください。"
            if entry.get("error") and entry["stage"] in {"queued", "freezing"}:
                # No business source or document has changed yet. Give back any
                # subset of reservations acquired, while this file is still leased.
                self.release(cloud, lib, actor, record, entry)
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

    def step(self, cloud, base, record, entry, persist):
        stage = entry["stage"]
        replace = record["action"] == "replace"
        if stage in {"queued", "freezing"}:
            frozen = cloud.freeze(entry["old"], entry["uploaded"], base, record["operationId"], entry.get("attemptId", entry["fileId"]))
            cloud.assert_bound(frozen, entry["old"], entry["uploaded"], base, record["operationId"], entry.get("attemptId", entry["fileId"]))
            entry["frozen"] = frozen
            self.move(entry, "reviewing_metadata" if replace else "removing_old_document")
            return
        if stage in REPAIR_STAGES:
            self.restore_step(cloud, entry)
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
            if cloud.retained_after_delete(frozen):
                entry["keptConcurrentSource"] = True
                self.move(entry, "completed")
            else:
                self.waiting(entry, "更新後の原本を保持したまま、文書IDと検索結果を確認しています。")
            return
        if stage == "promoting":
            cloud.promote(frozen)
            self.move(entry, "submitting")
        elif stage == "submitting":
            if cloud.new_visible(frozen):
                entry.pop("uncertain", None)
                self.move(entry, "removing_old_document")
            elif entry.get("uncertain"):
                if not self.waiting(entry, "取り込み結果が届いていません。再試行すると、同じ文書IDで確認してから再登録します。"):
                    entry["resubmitOnRetry"] = True
            else:
                # A request may reach Vertex even if its reply never arrives. Persist this
                # window first. On restart, observe before allowing an explicit resubmission.
                entry.update(uncertain=True, since=self.clock())
                if not persist():
                    return
                entry["operation"] = cloud.submit(frozen)
                entry.pop("uncertain", None)
                self.move(entry, "awaiting_import")
        elif stage == "awaiting_import":
            outcome = cloud.operation(entry["operation"])
            if outcome == "done":
                self.move(entry, "verifying_new")
            elif outcome == "missing":
                entry.update(uncertain=True, since=self.clock(), stage="submitting")
            elif outcome == "pending":
                self.waiting(entry, "取り込み処理が続いています。少し時間をおいて、元の受付から確認してください。")
            else:
                raise VersionConflict("検索登録の結果を確認できません。")
        elif replace and not cloud.new_visible(frozen):
            self.waiting(entry, "新版を検索結果で確認中です。時間をおいて、元の受付から確認してください。")
        elif stage == "verifying_new":
            self.move(entry, "removing_old_document")
        elif stage == "removing_old_document":
            if cloud.remove_old_doc(frozen) is not False:
                self.move(entry, "removing_old_source")
            else:
                self.waiting(entry, "旧版の削除が反映されるまで、時間をおいて再確認してください。")
        elif stage == "removing_old_source":
            if cloud.remove_old_source(frozen) is not False:
                self.move(entry, "verifying_absence")
            else:
                self.waiting(entry, "旧原本の状態を確認中です。時間をおいて再確認してください。")
        elif stage == "verifying_absence":
            if cloud.old_absent(frozen):
                self.move(entry, "completed")
            else:
                self.waiting(entry, "旧版が検索結果に残っています。時間をおいて、元の受付から確認してください。")
