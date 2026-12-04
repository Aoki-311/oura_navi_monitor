"""Register a confirmed generation already in GCS without writing the source object."""
from datetime import datetime, timezone
from hashlib import sha256
from math import isfinite
from pathlib import PurePosixPath
import re
from time import time
from uuid import UUID, uuid4, uuid5

from app.domain.material_paths import MaterialPathConflict, comparison_path, path_reservation
from app.domain.rag_diagnostics import import_guidance
from app.domain.rag_versions import MIME_TYPES, VersionConflict, digest
from app.repositories.material_catalog import CLOUD_ERRORS, business_file
from app.repositories.material_registration import ImportRejected
from app.services.material_dispatch import dispatch_view, require_dispatch_worker, validate_dispatch
from app.services.material_manifests import build_registration_row, encode_registration_manifest
from app.services.material_upload_batches import MaterialUploadBatches, StoredOwner, UploadIssue, paths


KIND = "existing_originals"
ACTIVE = {"queued", "prepared", "submitting", "importing", "verifying"}
TRY_LATER = "登録サービスと通信できませんでした。この受付から再試行してください。"


def fingerprint(base, batch, files):
    return digest([KIND, base, batch, sorted((f["path"], f["generation"]) for f in files)])


def selection_path(lib, path):
    return isinstance(path, str) and business_file(lib, path) and PurePosixPath(path).suffix.lower() in MIME_TYPES


def state_of(entries):
    states = {item["status"] for item in entries.values()}
    if "queued" in states:
        return "preparing"
    if states & {"prepared", "submitting", "importing"}:
        return "importing"
    if "verifying" in states:
        return "verifying"
    return "failed" if "failed" in states else "completed"


def row_for(lib, entry):
    path = entry["path"]
    item = {"targetPath": path, "sha256": entry["sha256"], "status": "uploaded"}
    # Old receipts pin the SHA-derived manifest path and GCS generation but do
    # not store its bytes. Rebuild exactly the format in which it was prepared.
    return build_registration_row(lib, item, path, source_generation=entry["generation"],
                                  legacy_ownership_fields="manifestFormat" not in entry)


class ExistingRegistration:
    """Same Job envelope as uploads; independent file state, manifest and operation IDs."""

    def __init__(self, lib, actor, batch_id, cloud, clock=time):
        self.lib, self.cloud, self.storage, self.clock = lib, cloud, cloud.storage, clock
        self.base = paths(lib, actor)
        self.owner = self.base.rsplit("/", 1)[-1]
        self.batch_id = str(UUID(str(batch_id)))
        self.path = f"{self.base}/registrations/{self.batch_id}.json"

    def new(self, files):
        entries = {}
        for source in files:
            path, version, size = source["path"], source["generation"], source["size"]
            key = str(uuid5(UUID(self.batch_id), path))
            entries[key] = {"path":path, "generation":version, "size":size, "status":"queued", "manifestFormat":2}
        record = {"kind":KIND, "binding":fingerprint(self.base, self.batch_id, entries.values()), "entries":entries}
        self.validate(record)
        return record

    def validate(self, record):
        validate_dispatch(record)
        entries = record["entries"]
        if (record["kind"] != KIND or not 1 <= len(entries) <= 100 or
                record["binding"] != fingerprint(self.base, self.batch_id, entries.values())):
            raise ValueError("invalid existing-source receipt")
        distinct = set()
        for key, f in entries.items():
            path, version = f["path"], f["generation"]
            canonical = comparison_path(path)
            if (not selection_path(self.lib, path) or str(uuid5(UUID(self.batch_id), path)) != key or
                    canonical in distinct or not re.fullmatch(r"[1-9][0-9]{0,19}", version) or
                    type(f["size"]) is not int or f["size"] < 1):
                raise ValueError("invalid original identity")
            distinct.add(canonical)
            if "manifestFormat" in f and (type(f["manifestFormat"]) is not int or f["manifestFormat"] != 2):
                raise ValueError("unknown manifest format")
            phase = f["status"]
            if phase == "failed":
                if type(f["retryable"]) is not bool or not isinstance(f["error"], str):
                    raise ValueError("invalid failure")
                phase = f["resume"]
            if phase not in ACTIVE | {"verified"}:
                raise ValueError("invalid existing-source stage")
            if phase != "queued":
                if not re.fullmatch(r"[a-f0-9]{64}", f["sha256"]) or not re.fullmatch(r"[1-9][0-9]{0,19}", f["manifestGeneration"]):
                    raise ValueError("invalid prepared file")
            if phase == "importing" and not self.cloud.index.valid_operation(f.get("operation")):
                raise ValueError("invalid operation")
            if phase == "verifying" and not isfinite(f["since"]):
                raise ValueError("invalid observation start")
        if "lease" in record or "leaseUntil" in record:
            UUID(record["lease"])
            if not isfinite(record["leaseUntil"]):
                raise ValueError("invalid lease")

    def read(self):
        record, version = self.storage.receipt(self.path)
        if record is not None:
            try:
                self.validate(record)
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                raise VersionConflict("原本と受付内容を照合できません。管理者に確認してください。") from exc
        return record, version

    def public(self, record):
        rows = record["entries"]
        phase = state_of(rows)
        files = []
        for key, f in rows.items():
            status = {"prepared":"queued", "submitting":"importing"}.get(f["status"], f["status"])
            files.append({"fileId":key, "path":f["path"], "generation":f["generation"], "status":status,
                          "documentId":row_for(self.lib, f)["id"] if "sha256" in f else "",
                          "stage":f["status"], "error":f.get("error",""), "retryable":f.get("retryable",False)})
        failed = [f for f in files if f["status"] == "failed"]
        result = {"batchId":self.batch_id, "kind":KIND, "library":self.lib.id, "bu":self.lib.bu, "state":phase,
                  "files":files, "error":f"{len(failed)}件の資料を登録できませんでした。" if phase == "failed" else "",
                  "retryable":phase == "failed" and any(f["retryable"] for f in failed)}
        if phase not in {"failed","completed"}:
            result["dispatch"] = dispatch_view(record, self.clock())
        return result

    def write(self, record, version):
        public = self.public(record)
        if "dispatch" not in public:
            record.pop("dispatch", None)
        summary = {k:public[k] for k in ("batchId","kind","library","bu","state","retryable")}
        rows = record["entries"].values()
        summary.update(updatedAt=datetime.fromtimestamp(self.clock(), timezone.utc).isoformat(),
                       firstFilename=PurePosixPath(next(iter(record["entries"].values()))["path"]).name,
                       fileCount=len(rows), completedCount=sum(f["status"] == "verified" for f in rows),
                       failedCount=sum(f["status"] == "failed" for f in rows))
        return self.storage.save_receipt(self.path, record, version, summary)

    @staticmethod
    def retry(record):
        for f in record["entries"].values():
            if f["status"] == "failed" and f["retryable"]:
                f["status"] = f.pop("resume")
                f.pop("retryable")
                f.pop("error")
                if f["status"] == "verifying":
                    f.pop("since", None)

    def manifest(self, f):
        row = row_for(self.lib, f)
        data = encode_registration_manifest([row])
        return row, f"{self.base}/registrations/{self.batch_id}/{sha256(data).hexdigest()}/manifest.jsonl", data

    def reserve(self, key, f):
        lock = path_reservation(self.lib, f["path"])
        marker = {"owner":self.owner, "existingBatch":self.batch_id, "fileId":key}
        MaterialUploadBatches.reserve_add(self.storage, self.cloud.storage.http, self.lib, lock, marker)

    @staticmethod
    def fail(f, error, *, retryable, resume):
        f.update(status="failed", error=error, retryable=retryable, resume=resume)

    def advance(self, worker, retry, lease_seconds, index_wait):
        record, version = self.read()
        phase = state_of(record["entries"])
        if phase == "completed" or (phase == "failed" and not retry):
            return self.public(record)
        require_dispatch_worker(record, worker)
        if record.get("leaseUntil", 0) > self.clock():
            return self.public(record)
        if phase == "failed":
            self.reset(record)
        entries = record["entries"]
        active = [key for key,f in entries.items() if f["status"] in ACTIVE]
        if not active:
            return self.public(record)
        keys = list(entries)
        start = keys.index(record["cursor"]) + 1 if record.get("cursor") in entries else 0
        key = next(k for k in keys[start:] + keys[:start] if k in active)
        lease = str(uuid4())
        record.update(lease=lease, leaseUntil=self.clock()+lease_seconds, cursor=key)
        if not self.write(record, version):
            return self.public(self.read()[0])
        f = entries[key]
        try:
            self.step(record, key, f, worker, index_wait)
        except ImportRejected as exc:
            self.fail(f, str(exc), retryable=True, resume="prepared")
        except (VersionConflict, UploadIssue) as exc:
            if f["status"] == "submitting":
                self.observe(f, unknown=True)
            elif f.get("uncertain") and isinstance(exc, VersionConflict):
                self.reconcile_conflict(f, str(exc), index_wait)
            else:
                retryable = isinstance(exc, MaterialPathConflict) or isinstance(exc, UploadIssue) and exc.status in (409,429,503)
                self.fail(f, str(exc), retryable=retryable, resume=f["status"])
        except CLOUD_ERRORS:
            if f["status"] == "submitting":
                self.observe(f, unknown=True)
            else:
                self.fail(f, TRY_LATER, retryable=True, resume=f["status"])
        saved, version = self.read()
        if saved.get("lease") != lease:
            return self.public(saved)
        require_dispatch_worker(saved, worker)
        if saved.get("dispatch"):
            record["dispatch"] = saved["dispatch"]
        record.pop("lease")
        record.pop("leaseUntil")
        return self.public(record if self.write(record, version) else self.read()[0])

    def reconcile_conflict(self, f, message, index_wait):
        # The confirmed version can disappear while an unacknowledged import is
        # still running. Only observe the outcome. Never import either version
        # from this receipt once a conflict has been observed.
        f["conflict"] = message
        f["status"] = "verifying"
        f.setdefault("since", self.clock())
        try:
            pending = self.cloud.index.imports_pending()
        except (*CLOUD_ERRORS, VersionConflict):
            pending = True
        if not pending:
            f["uncertain"] = False
            self.fail(f, message, retryable=False, resume="verifying")
        elif self.clock() - f["since"] >= index_wait:
            self.fail(f, "前の登録処理の終了を確認できません。この受付から状況を再確認してください。",
                      retryable=True, resume="verifying")

    def reset(self, record):
        self.retry(record)
        for f in record["entries"].values():
            if f["status"] == "verifying" and "since" not in f:
                f["since"] = self.clock()

    def observe(self, f, *, unknown=False):
        f.update(status="verifying", since=self.clock(), uncertain=unknown)
        f.pop("operation", None)

    def step(self, record, key, f, worker, index_wait):
        cloud = self.cloud
        status = f["status"]
        if f.get("conflict"):
            self.reconcile_conflict(f, f["conflict"], index_wait)
            return
        if status == "submitting":
            # An intent was durable before the RPC, but its result was never saved.
            self.observe(f, unknown=True)
            return
        if status == "queued":
            self.reserve(key, f)
            cloud.check_generation({"targetPath":f["path"]}, f["generation"])
            checksum = cloud.hash_original(f)
            # A queued file has not yet pinned a manifest, even on an older receipt.
            f["manifestFormat"] = 2
            row, manifest_path, data = self.manifest({**f, "sha256":checksum})
            cloud.check_original_registration(f, row)
            generation = cloud.write_manifest(manifest_path, data, self.batch_id)
            f.update(status="prepared", sha256=checksum, manifestGeneration=generation)
            return
        row, manifest_path, _ = self.manifest(f)
        if status == "prepared":
            self.reserve(key, f)
            meta = self.storage.metadata(manifest_path)
            if not meta or str(meta["generation"]) != f["manifestGeneration"]:
                raise VersionConflict("確認した manifest が変更されています。管理者に確認してください。")
            cloud.check_original_registration(f, row)
            if cloud.current_document(row):
                self.observe(f)
                return
            if f.get("uncertain") and cloud.index.imports_pending():
                # A lost acknowledgement has no operation ID to poll. Restrict this
                # check to this ambiguous file; ordinary receipts run independently.
                self.observe(f, unknown=True)
                return
            # Even if a change occurred while reading the datastore inventory, catch
            # it before submission. An external replacement during import is checked
            # again before the result can be marked verified.
            cloud.check_generation({"targetPath":f["path"]}, f["generation"])
            saved, version = self.read()
            require_dispatch_worker(saved, worker)
            if saved.get("lease") != record["lease"]:
                return
            if saved.get("dispatch"):
                record["dispatch"] = saved["dispatch"]
            f["status"] = "submitting"
            if not self.write(record, version):
                f["status"] = "prepared"
                return
            f["operation"] = cloud.index.submit_manifest(f"gs://{self.lib.bucket}/{manifest_path}")
            f.update(status="importing", uncertain=False)
            return
        if status == "importing":
            phase, diagnostic = cloud.index.operation(f["operation"])
            if phase == "waiting":
                return
            if phase == "failed":
                if cloud.current_document(row):
                    self.observe(f)
                else:
                    reason = import_guidance((diagnostic or {}).get("category"))
                    self.fail(f, "RAG検索に登録できませんでした。" + reason, retryable=True, resume="prepared")
                return
            self.observe(f, unknown=phase == "missing")
            return
        cloud.check_generation({"targetPath":f["path"]}, f["generation"])
        if cloud.current_document(row) and cloud.index.searchable(row):
            cloud.check_generation({"targetPath":f["path"]}, f["generation"])
            f.update(status="verified", uncertain=False)
        elif self.clock() - f["since"] >= index_wait:
            if f.get("uncertain"):
                self.fail(f, "登録の受付結果を確認できません。この受付から登録状態を再確認してください。",
                          retryable=True, resume="prepared")
            else:
                self.fail(f, "検索への反映を待っています。この受付から再確認してください。",
                          retryable=True, resume="verifying")


def released_existing_path(storage, lib, key, marker):
    """A peer can reclaim a reservation only after validating its owning receipt."""
    batch = str(UUID(marker["existingBatch"]))
    base = paths(lib, StoredOwner(marker["owner"]))
    record, _ = storage.receipt(f"{base}/registrations/{batch}.json")
    f = record["entries"][marker["fileId"]]
    if (record["kind"] != KIND or record["binding"] != fingerprint(base, batch, record["entries"].values())
            or str(uuid5(UUID(batch), f["path"])) != marker["fileId"] or path_reservation(lib, f["path"]) != key):
        raise ValueError("invalid existing source reservation")
    return f["status"] == "verified" or (f["status"] == "failed" and not f.get("uncertain")
                                         and f["resume"] not in {"submitting", "importing"})
