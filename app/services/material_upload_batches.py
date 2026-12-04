"""Persist the originals-upload step. RAG registration requires a later explicit action."""
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import PurePosixPath
from time import time
from typing import Literal
from uuid import UUID, uuid4
import re

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.domain.material_paths import check_new_source_reference, check_path_owners, comparison_path, destination, path_reservation
from app.domain.rag_versions import MIME_TYPES, VersionConflict, digest
from app.repositories.material_catalog import CLOUD_ERRORS, MaterialCatalog, authenticated_session, business_file, safe_path
from app.repositories.material_storage import MaterialStorage
from app.services.rag_uploads import DOCUMENT_ID, MAX_UPLOAD_BYTES, uploaded_filename, validate_upload

MAX_FILES = 100


class UploadIssue(Exception):
    def __init__(self, status, message, *, permanent=False):
        super().__init__(message)
        self.status = status
        self.permanent = permanent


class ConfirmedCollision(UploadIssue):
    def __init__(self):
        super().__init__(409, "保存先に同名のファイルがあります。既存のファイルは保持されています。", permanent=True)


FILE_ERRORS = (VersionConflict, UploadIssue) + CLOUD_ERRORS


class StrictRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class OldObject(StrictRequest):
    path: str = Field(min_length=1, max_length=1024)
    docId: str = Field(pattern=DOCUMENT_ID)
    generation: str = Field(pattern=r"^[1-9][0-9]{0,19}$")


class UploadFile(StrictRequest):
    fileId: UUID
    relativePath: str = Field(min_length=1, max_length=1024)
    size: int = Field(strict=True, ge=1, le=MAX_UPLOAD_BYTES)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    old: OldObject | None = None


class UploadPlan(StrictRequest):
    batchId: UUID
    mode: Literal["add", "replace"]
    prefix: str = Field(min_length=1, max_length=1024)
    files: list[UploadFile] = Field(min_length=1, max_length=MAX_FILES)


@dataclass(frozen=True)
class StoredOwner:
    """Internal worker identity recovered from a scoped server receipt path."""
    digest: str

    def __post_init__(self):
        if not re.fullmatch("[0-9a-f]{64}", self.digest):
            raise ValueError("Invalid receipt owner")


def paths(lib, actor):
    owner = actor.digest if isinstance(actor, StoredOwner) else sha256(actor.strip().lower().encode()).hexdigest()
    return f"_monitor_uploads/v1/{lib.bu}/{lib.id}/{owner}"


def claim_workflow(storage, lib, actor, batch_id, workflow):
    """A replacement upload can have only one writer, even across different web revisions supporting the gate."""
    base = paths(lib, actor)
    path = f"{base}/replacement-workflows/{UUID(str(batch_id))}.json"
    marker = {"workflow": workflow, "scope": digest([base, str(batch_id), workflow])}
    for _ in range(4):
        stored, version = storage.receipt(path)
        if stored is not None:
            if stored != marker:
                raise UploadIssue(409, "このアップロードは別の登録手続きで受け付けています。元の受付をご確認ください。")
            return
        if storage.save_receipt(path, marker, version, {"workflow": workflow}):
            return
    raise UploadIssue(503, "受付を確認できませんでした。同じ画面から再試行してください。")


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def summary(batch):
    return {**{k: batch[k] for k in ("batchId", "library", "bu", "mode", "prefix", "state", "updatedAt")},
            "fileCount": len(batch["files"]),
            "uploadedCount": sum(f["status"] == "uploaded" for f in batch["files"]),
            "excludedCount": sum(f["status"] == "excluded" for f in batch["files"])}


def prepare(lib, plan):
    if not safe_path(lib, plan.prefix) or len(plan.prefix.encode()) > 1024:
        raise UploadIssue(400, "対象ライブラリ内の保存先を選択してください。")
    file_ids, targets, old_paths, old_ids = set(), set(), set(), set()
    rows = []
    for item in plan.files:
        parts = item.relativePath.split("/")
        name = parts[-1]
        uploaded_filename(name)
        if name.lower().endswith(".txt") and item.size > 2_500_000:
            raise UploadIssue(400, "TXT は 2.5 MB 以下のファイルを選択してください。")
        if any(not part or part != part.strip() or part.startswith(".") or len(part.encode()) > 255
               or any(c in '\\:*?"<>|' or ord(c) < 32 or ord(c) == 127 for c in part) for part in parts):
            raise UploadIssue(400, "フォルダ名とファイル名を確認してください。")
        old = item.old
        if plan.mode == "replace":
            if (not old or len(parts) != 1 or not business_file(lib, old.path)
                    or not old.path.startswith(plan.prefix + "/") or len(old.path.encode()) > 1024):
                raise UploadIssue(400, "このライブラリで照合した旧資料ごとに、新しいファイルを1件指定してください。")
            if old.path in old_paths or old.docId in old_ids:
                raise UploadIssue(409, "同じ旧資料が複数回選択されています。")
            old_paths.add(old.path)
            old_ids.add(old.docId)
            directory = old.path.rsplit("/", 1)[0]
        else:
            if old:
                raise UploadIssue(400, "追加の場合は旧資料を指定できません。")
            directory = plan.prefix
        target = destination(directory + "/" + item.relativePath, old.model_dump() if old else None)
        if not business_file(lib, target) or len(target.encode()) > 1024:
            raise UploadIssue(400, "保存先のパスまたはファイル名を確認してください。")
        comparison = comparison_path(target)
        if comparison in targets or item.fileId in file_ids:
            raise UploadIssue(409, "同じ保存先のファイルが複数あります。選択内容を確認してください。")
        targets.add(comparison)
        file_ids.add(item.fileId)
        rows.append({**item.model_dump(mode="json", exclude_none=True), "targetPath": target, "status": "pending"})
    return {"batchId": str(plan.batchId), "library": lib.id, "bu": lib.bu,
            "mode": plan.mode, "prefix": plan.prefix, "files": rows, "state": "uploading", "updatedAt": timestamp()}


def batch_state(files):
    states = {f["status"] for f in files}
    if states <= {"uploaded", "excluded"}:
        return "awaiting_confirmation" if "uploaded" in states else "closed"
    if states != {"pending"}:
        return "partial"
    return "uploading"


def object_path(lib, actor, batch_id, row):
    if row.get("old"):
        return f"{paths(lib, actor)}/staged/{batch_id}/{row['fileId']}/{row['relativePath']}"
    return row["targetPath"]


def can_exclude(row):
    return (row["status"] == "failed" and row.get("_permanent") is True
            and not row.get("_active") and not row.get("_uncertain"))


def public_receipt(batch):
    def public_file(row):
        return {**{k: v for k, v in row.items() if not k.startswith("_")},
                "targetPath": destination(row["targetPath"], row.get("old")), "canExclude": can_exclude(row)}
    return {**{k: v for k, v in batch.items() if not k.startswith("_")},
            "files": [public_file(row) for row in batch["files"]]}


def validate_receipt(lib, actor, path, batch):
    # Source buckets can also be accessed by other cloud workflows. Derive all
    # writable paths again from the scoped plan, including on retries.
    failure = UploadIssue(409, "保存履歴の内容を確認できません。管理者にお問い合わせください。")
    try:
        plan_fields = {k: batch[k] for k in ("batchId", "mode", "prefix")}
        file_keys = ("fileId", "relativePath", "size", "sha256", "old")
        plan_fields["files"] = [{k: row[k] for k in file_keys if k in row} for row in batch["files"]]
        plan = UploadPlan.model_validate(plan_fields)
        expected = prepare(lib, plan)
        base = paths(lib, actor)
        if (batch["library"] != lib.id or batch["bu"] != lib.bu or batch["_owner"] != base.rsplit("/", 1)[1]
                or path != f"{base}/batches/{plan.batchId}.json" or batch["batchId"] != str(plan.batchId)
                or batch["state"] != batch_state(batch["files"])):
            raise failure
        for row, planned in zip(batch["files"], expected["files"], strict=True):
            valid_paths = {planned["targetPath"]}
            if old := row.get("old"):
                # Pre-existing receipts record the upload spelling for equivalent names.
                valid_paths.add(old["path"].rsplit("/", 1)[0] + "/" + row["relativePath"])
            if row["targetPath"] not in valid_paths or row["status"] not in {"uploaded", "pending", "failed", "excluded"}:
                raise failure
            if (not isinstance(row.get("_active", {}), dict) or
                    any(not isinstance(t, (float, int)) for t in row.get("_active", {}).values())):
                raise failure
            if row["status"] == "excluded" and (not row.get("error") or row.get("_active") or row.get("_uncertain")):
                raise failure
            if row["status"] == "uploaded":
                uri = f"gs://{lib.bucket}/{object_path(lib, actor, plan.batchId, planned)}"
                if row.get("uri") != uri or not re.fullmatch(r"[1-9][0-9]{0,19}", str(row.get("generation", ""))):
                    raise failure
            elif "uri" in row or "generation" in row:
                raise failure
        return batch
    except (ValueError, TypeError, KeyError, UploadIssue) as exc:
        if exc is failure:
            raise
        raise failure from exc


class HistoryRow(StrictRequest):
    batchId: UUID
    library: str
    bu: str
    mode: Literal["add", "replace"]
    prefix: str
    state: Literal["uploading", "partial", "awaiting_confirmation", "closed"]
    updatedAt: datetime
    fileCount: int = Field(strict=True, ge=1, le=MAX_FILES)
    uploadedCount: int = Field(strict=True, ge=0, le=MAX_FILES)
    excludedCount: int = Field(default=0, strict=True, ge=0, le=MAX_FILES)


def same_plan(current, candidate):
    def inputs(batch):
        files = [{k: f.get(k) for k in ("fileId", "relativePath", "size", "sha256", "old")} for f in batch["files"]]
        return [batch[k] for k in ("library", "bu", "mode", "prefix")] + [files]
    return inputs(current) == inputs(candidate)


class MaterialUploadBatches:
    def __init__(self, sessions=authenticated_session, *, allow_replacement_uploads=True):
        self.sessions = sessions
        self.allow_replacement_uploads = allow_replacement_uploads

    def require_writable_mode(self, mode):
        if mode == "replace" and not self.allow_replacement_uploads:
            raise UploadIssue(409, "この環境では資料の差し替えを受け付けていません。")

    @staticmethod
    def _receipt_path(lib, actor, batch_id):
        return f"{paths(lib, actor)}/batches/{batch_id}.json"

    @staticmethod
    def _read(storage, path, lib, actor):
        batch, version = storage.receipt(path)
        if batch is None:
            raise UploadIssue(404, "このアップロード履歴が見つかりません。")
        return validate_receipt(lib, actor, path, batch), version

    def list(self, lib, actor, cursor=""):
        prefix = paths(lib, actor) + "/batches/"
        with self.sessions() as http:
            try:
                items, more = MaterialStorage(http, lib).recent_receipts(prefix, 20, cursor)
            except ValueError as exc:
                raise UploadIssue(400, "保存履歴のページを選び直してください。") from exc
        batches = []
        for name, value in items:
            try:
                row = HistoryRow.model_validate(value)
            except ValidationError as exc:
                raise UploadIssue(409, "保存履歴の表示内容を確認できません。") from exc
            if (name != f"{prefix}{row.batchId}.json" or row.library != lib.id or row.bu != lib.bu
                    or not safe_path(lib, row.prefix) or row.uploadedCount + row.excludedCount > row.fileCount):
                raise UploadIssue(409, "保存履歴の対象ライブラリを確認できません。")
            batches.append(row.model_dump(mode="json"))
        return {"batches": batches, "nextPageToken": more}

    def get(self, lib, actor, batch_id):
        with self.sessions() as http:
            batch, _ = self._read(MaterialStorage(http, lib), self._receipt_path(lib, actor, batch_id), lib, actor)
            return public_receipt(batch)

    def create(self, lib, actor, plan):
        self.require_writable_mode(plan.mode)
        candidate = prepare(lib, plan)
        candidate["_owner"] = paths(lib, actor).rsplit("/", 1)[1]
        path = self._receipt_path(lib, actor, plan.batchId)
        with self.sessions() as http:
            storage = MaterialStorage(http, lib)
            current, _ = storage.receipt(path)
            if current is None:
                if plan.mode == "replace":
                    # Enforce the same unambiguous match the picker requires,
                    # including for an API client submitting its own row.
                    indexed, complete, _ = MaterialCatalog(self.sessions)._scan(lib, index=True)
                    if not complete:
                        raise UploadIssue(503, "検索登録を照合できません。しばらくしてからもう一度お試しください。")
                    for row in candidate["files"]:
                        old = row["old"]
                        if indexed.get(old["path"]) != {old["docId"]} or not storage.check_old(old):
                            raise UploadIssue(409, "旧資料の登録内容が変わっています。再検索してください。")
                if storage.save_receipt(path, candidate, "0", summary(candidate)):
                    return public_receipt(candidate)
                current, _ = self._read(storage, path, lib, actor)
            else:
                validate_receipt(lib, actor, path, current)
            if not same_plan(current, candidate):
                raise UploadIssue(409, "この受付番号はすでに使用されています。新しい受付でやり直してください。")
            return public_receipt(current)

    @staticmethod
    def _file(batch, file_id):
        row = next((f for f in batch["files"] if f["fileId"] == str(file_id)), None)
        if not row:
            raise UploadIssue(404, "この受付に指定のファイルはありません。")
        return row

    def _update(self, storage, path, lib, actor, file_id, change):
        for _ in range(12):
            batch, version = self._read(storage, path, lib, actor)
            self.require_writable_mode(batch["mode"])
            row = self._file(batch, file_id)
            if not change(row):
                return public_receipt(batch)
            batch["state"] = batch_state(batch["files"])
            batch["updatedAt"] = timestamp()
            if storage.save_receipt(path, batch, version, summary(batch)):
                return public_receipt(batch)
        raise UploadIssue(503, "ほかのファイルの保存中です。少し待ってからもう一度お試しください。")

    def exclude(self, lib, actor, batch_id, file_id):
        def remove_from_batch(row):
            if row["status"] == "excluded":
                return False
            if not can_exclude(row):
                raise UploadIssue(409, "このファイルは現在、対象から除外できません。保存状況を確認してください。")
            row["status"] = "excluded"
            return True
        with self.sessions() as http:
            path = self._receipt_path(lib, actor, batch_id)
            return self._update(MaterialStorage(http, lib), path, lib, actor, file_id, remove_from_batch)

    @staticmethod
    def can_release_upload(storage, lib, key, marker):
        owner = StoredOwner(marker["owner"])
        batch_id = UUID(marker["uploadBatch"])
        store_path = MaterialUploadBatches._receipt_path(lib, owner, batch_id)
        prior, _ = MaterialUploadBatches._read(storage, store_path, lib, owner)
        row = MaterialUploadBatches._file(prior, UUID(marker["fileId"]))
        if prior["mode"] != "add" or path_reservation(lib, row["targetPath"]) != key:
            raise VersionConflict("保存先と元の受付を照合できません。")
        return row["status"] in {"uploaded", "excluded"} or (
            row["status"] == "failed" and not row.get("_active") and not row.get("_uncertain"))

    @staticmethod
    def reserve_add(storage, http, lib, key, marker):
        # Reuse the mutation guard and its terminal-receipt verification for all writers.
        from app.repositories.material_mutations import MutationCloud
        from app.services.material_mutations import MaterialMutations
        cloud = MutationCloud(http, lib)
        cloud.storage = storage
        try:
            MaterialMutations().take_reservation(cloud, lib, key, marker)
        except VersionConflict as exc:
            raise UploadIssue(409, str(exc)) from exc

    @staticmethod
    def release_add(storage, lib, key, marker):
        previous, version = storage.receipt(key)
        if previous == marker and MaterialUploadBatches.can_release_upload(storage, lib, key, marker):
            storage.save_receipt(key, {"available": True}, version, {})

    def check_add_destination(self, lib, row):
        catalog = MaterialCatalog(self.sessions)
        sources, sources_complete, _ = catalog._scan(lib, index=False)
        refs, docs_complete, _ = catalog._scan(lib, index=True)
        if not sources_complete or not docs_complete:
            raise UploadIssue(503, "保存先と登録済みの引用リンクを照合できません。時間をおいて再試行してください。")
        target = row["targetPath"]
        # An add writes its index only after the user confirms a completed upload.
        check_new_source_reference(refs, target)
        check_path_owners({comparison_path(target)}, sources, refs, {target}, set())

    def put(self, lib, actor, batch_id, file_id, data):
        path = self._receipt_path(lib, actor, batch_id)
        token = str(uuid4())
        with self.sessions() as http:
            storage = MaterialStorage(http, lib)
            batch, _ = self._read(storage, path, lib, actor)
            self.require_writable_mode(batch["mode"])
            row = self._file(batch, file_id)
            if row["status"] == "excluded":
                raise UploadIssue(409, "このファイルは今回の対象から除外されています。")
            if len(data) != row["size"] or sha256(data).hexdigest() != row["sha256"]:
                raise UploadIssue(409, "受付時とファイルの内容が異なります。同じファイルを選び直してください。")

            def claim(current):
                if current["status"] == "uploaded":
                    return False
                if current["status"] == "excluded":
                    raise UploadIssue(409, "このファイルは今回の対象から除外されています。")
                active = current.setdefault("_active", {})
                now = time()
                # A crashed worker might have handed the bytes to Storage. A
                # retry can recover them, but exclusion is unsafe until then.
                for stale in [k for k, start in active.items() if start < now - 180]:
                    del active[stale]
                    current["_uncertain"] = True
                if len(active) >= 4:
                    raise UploadIssue(429, "このファイルを保存中です。少し待ってから再試行してください。")
                active[token] = now
                return True

            def update(change):
                return self._update(storage, path, lib, actor, file_id, change)

            claimed = update(claim)
            if self._file(claimed, file_id)["status"] == "uploaded":
                return claimed
            write_attempted = False
            marker = {"owner": paths(lib, actor).rsplit("/", 1)[1], "uploadBatch": str(batch_id), "fileId": str(file_id)}
            key = path_reservation(lib, row["targetPath"])
            guarded = False
            try:
                validate_upload(row["relativePath"], data)
                object_name = object_path(lib, actor, batch_id, row)
                tags = {"monitor-batch": str(batch_id), "monitor-file": str(file_id), "sha256": row["sha256"],
                        "monitor-owner": paths(lib, actor).rsplit("/", 1)[1]}
                generation = None
                if old := row.get("old"):
                    # If the first response was lost after staging, recover
                    # the exact previously saved generation even if the old
                    # document changed later. No old file is written here.
                    # Registration must verify the old reference again.
                    staged = storage.existing_upload(object_name, data, tags)
                    if staged:
                        ours, generation = staged
                        if not ours:
                            raise ConfirmedCollision()
                    else:
                        if not storage.check_old(old):
                            raise UploadIssue(409, "旧資料の内容が変更されています。旧資料を再検索してください。", permanent=True)
                        if destination(row["targetPath"], old) != old["path"] and storage.metadata(row["targetPath"]):
                            raise UploadIssue(409, "保存先には同名の資料があります。別のファイル名を指定してください。",
                                              permanent=True)
                else:
                    self.reserve_add(storage, http, lib, key, marker)
                    guarded = True
                    try:
                        self.check_add_destination(lib, row)
                    except VersionConflict as exc:
                        raise UploadIssue(409, str(exc), permanent=True) from exc
                if generation is None:
                    write_attempted = True
                    mime = MIME_TYPES[PurePosixPath(object_name).suffix.lower()]
                    generation = storage.insert_original(object_name, mime, data, tags)
                    if generation is None:
                        raise ConfirmedCollision()
            except FILE_ERRORS as exc:
                if isinstance(exc, VersionConflict):
                    reason = UploadIssue(400, str(exc), permanent=True)
                elif isinstance(exc, UploadIssue):
                    reason = exc
                else:
                    reason = UploadIssue(503, "Cloud Storage または検索登録を確認できません。再試行してください。")
                def failed(current):
                    if current["status"] in {"uploaded", "excluded"}:
                        return False
                    current.get("_active", {}).pop(token, None)
                    current.update(status="failed", error=str(reason), _permanent=reason.permanent)
                    if isinstance(reason, ConfirmedCollision) and not current.get("_active"):
                        # The current generation belongs to someone else; the
                        # create-only write cannot overwrite that generation.
                        current.pop("_uncertain", None)
                    if write_attempted and not reason.permanent:
                        current["_uncertain"] = True
                    return True
                update(failed)
                if guarded:
                    self.release_add(storage, lib, key, marker)
                if reason is exc:
                    raise
                raise reason from exc

            def succeeded(current):
                if current["status"] == "uploaded":
                    return False
                if current["status"] == "excluded":
                    raise UploadIssue(409, "除外済みの履歴を更新できません。管理者にお問い合わせください。")
                for key in ("_active", "_uncertain", "_permanent", "error"):
                    current.pop(key, None)
                current.update(status="uploaded", generation=generation, uri=f"gs://{lib.bucket}/{object_name}")
                return True
            response = update(succeeded)
            if guarded:
                self.release_add(storage, lib, key, marker)
            return response
