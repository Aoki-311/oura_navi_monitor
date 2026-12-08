"""Register a confirmed generation already in GCS without writing the source object."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from hashlib import sha256
import logging
from math import isfinite
from pathlib import PurePosixPath
import re
from time import time
from uuid import UUID, uuid5

from app.domain.material_paths import MaterialPathConflict, comparison_path, path_reservation
from app.domain.rag_diagnostics import import_guidance, parse_failure_guidance
from app.domain.rag_versions import MIME_TYPES, VersionConflict, digest
from app.material_registration_protocol import require_supported_registration
from app.repositories.material_lineage import index_output
from app.repositories.material_directory_requests import index_existing_consent
from app.repositories.material_catalog import CLOUD_ERRORS, business_file
from app.repositories.material_storage import ImportProtectionUnavailable
from app.repositories.material_parse_failures import record_parse_failure
from app.repositories.material_registration import DocumentParseFailure, ImportRejected
from app.services.material_document_proof import proof_reason_code, verified_now, verify_source_and_manifests
from app.services.material_dispatch import dispatch_view, require_dispatch_worker, retain_terminal_dispatch, validate_dispatch
from app.services.material_import_holds import (
    MANUAL_CONFIRMATION, MANUAL_MESSAGE, PENDING_MESSAGE, next_lease, recovered_import_proof,
    recovery_details, release_sources, save_progress, save_recovered_import, submit_protected, validate_protection,
)
from app.services.material_manifests import build_registration_row, encode_registration_manifest
from app.services.material_upload_batches import MaterialUploadBatches, StoredOwner, UploadIssue, paths


KIND = "existing_originals"
ACTIVE = {"queued", "prepared", "submitting", "importing", "verifying"}
TRY_LATER = "登録サービスと通信できませんでした。この受付から再試行してください。"


def fingerprint(base, batch, files):
    return digest([KIND, base, batch, sorted((f["path"], f["generation"]) for f in files)])


def index_registration_output(ctx, entry, path, generation, *, storage=None):
    if not entry.get("folderOutputIndexed"):
        index_output(ctx.storage if storage is None else storage, ctx.lib, ctx.owner, ctx.batch_id, path, generation)
        entry["folderOutputIndexed"] = True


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


def previous_import(index, uri, receipt, *, read_only=False):
    operation = receipt.get("operation")
    if operation and index.valid_operation(operation):
        state, diagnostic = index.operation(operation)
        if state != "missing":
            return {"waiting": "pending", "done": "succeeded", "failed": "failed"}[state], diagnostic
    if read_only:
        state, diagnostic = index.submission_result(uri, receipt.get("attemptToken"), read_only=True)
    else:
        state, diagnostic = index.submission_result(uri, receipt.get("attemptToken"))
    if state not in {"pending", "unknown", "succeeded", "failed"}:
        raise VersionConflict("前の登録結果を確認できません。")
    return state, diagnostic


def registration_import_result(index, uri, receipt):
    if receipt.get("recoveredImport") == recovered_import_proof(uri, receipt):
        if lines := receipt.get("recoveredParseLines"):
            manifest = sha256(uri.encode()).hexdigest()
            return "failed", {"parseFailure": True, "failureCount": len(lines),
                              "parseFailureLines": [[manifest, line] for line in lines]}
        return "succeeded", None
    try:
        return previous_import(index, uri, receipt)
    except VersionConflict:
        # A mismatched provider receipt cannot prove either success or failure.
        # Keep its source protected and allow a later recheck of the same request.
        return "untrusted", None


def branch_confirmed_idle(index):
    try:
        return index.imports_pending() is False
    except (*CLOUD_ERRORS, VersionConflict):
        # Incomplete operation listings cannot prove the import finished. They
        # also say nothing about the source's identity or the manifest's content.
        return False


def confirmed_parse_failure(cloud, lib, path, generation, row, *, diagnostic=None, manifest_versions=()):
    """Only attribute a permanent failure to the original generation and document we approved."""
    verify_source_and_manifests(cloud, path, generation, manifest_versions)
    try:
        cloud.current_document(row, allow_self_parent=True)
    except DocumentParseFailure as exc:
        if not diagnostic:
            return str(exc)
    if diagnostic:
        record_parse_failure(cloud.storage, lib, path, generation, row, failed_at=diagnostic.get("parseFailureTime"))
        return parse_failure_guidance(row["content"]["mimeType"])
    return ""


def recover_registration(ctx, record, receipt, manifest_path, approved, worker):
    """Reconcile an unacknowledged attempt from independent, scoped evidence."""
    manifest = ctx.storage.metadata(manifest_path)
    if not manifest or str(manifest["generation"]) != receipt["manifestGeneration"]:
        return "unknown", None
    inventory = None
    failed = []
    for line, (path, generation, row, cursor) in enumerate(approved, 1):
        parse_failed = False
        try:
            if not verified_now(ctx.cloud, path, generation, row, allow_self_parent=True, search_cursor=cursor,
                                manifest_versions=((manifest_path, receipt["manifestGeneration"]),)):
                return "unknown", None
        except DocumentParseFailure:
            parse_failed = True
        except VersionConflict:
            return "unknown", None
        if inventory is None:
            inventory = ctx.cloud.final_inventory()
        try:
            if not inventory.confirms_registration(path, generation, row, parse_failed=parse_failed):
                return "unknown", None
        except VersionConflict:
            return "unknown", None
        if parse_failed:
            failed.append(line)
    if not branch_confirmed_idle(ctx.cloud.index):
        return "unknown", None
    uri = f"gs://{ctx.lib.bucket}/{manifest_path}"
    save_recovered_import(ctx, record, receipt, uri, worker, parse_lines=failed)
    return registration_import_result(ctx.cloud.index, uri, receipt)


class ExistingRegistration:
    """Same Job envelope as uploads; independent file state, manifest and operation IDs."""

    def __init__(self, lib, actor, batch_id, cloud, clock=time, *, verification_cloud=None):
        self.lib, self.cloud, self.storage, self.clock = lib, cloud, cloud.storage, clock
        self.verification_cloud = verification_cloud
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
        record = {"kind":KIND, "parseDiagnostics": True, "binding":fingerprint(self.base, self.batch_id, entries.values()), "entries":entries}
        self.validate(record)
        return record

    def index_directory(self, record):
        if (record.get("kind") != KIND or record.get("directoryIndexVersion") == 1
                or record.get("directoryIndexRetryAt", 0) > self.clock()):
            return False
        indexed = set(record.get("directoryIndexedFiles", []))
        missing = [key for key in record["entries"] if key not in indexed]

        def publish(key):
            file = record["entries"][key]
            try:
                if self.verification_cloud is None or len(missing) == 1:
                    index_existing_consent(self.storage, self.lib, self.owner, self.batch_id, file)
                else:
                    with self.verification_cloud(self.lib) as cloud:
                        index_existing_consent(cloud.storage, self.lib, self.owner, self.batch_id, file)
                return key
            except (VersionConflict, *CLOUD_ERRORS):
                # An auxiliary folder locator must not interrupt the Job or undo
                # another file's migration. The authoritative receipt stays intact.
                return None

        if self.verification_cloud is None or len(missing) <= 1:
            indexed.update(filter(None, map(publish, missing)))
        else:
            with ThreadPoolExecutor(max_workers=min(6, len(missing))) as pool:
                indexed.update(filter(None, pool.map(publish, missing)))
        if indexed == record["entries"].keys():
            record["directoryIndexVersion"] = 1
            record.pop("directoryIndexedFiles", None)
            record.pop("directoryIndexRetryAt", None)
        else:
            record["directoryIndexedFiles"] = sorted(indexed)
            record["directoryIndexRetryAt"] = self.clock() + 30
        return True

    def validate_scope(self, record):
        if (record["kind"] != KIND or
                record["binding"] != fingerprint(self.base, self.batch_id, record["entries"].values())):
            raise ValueError("invalid existing-source scope")

    def validate_identity(self, key, entry):
        if str(uuid5(UUID(self.batch_id), entry["path"])) != key:
            raise ValueError("invalid original ID")

    def row(self, entry):
        return row_for(self.lib, entry)

    def validate(self, record):
        require_supported_registration(record)
        validate_dispatch(record)
        self.validate_scope(record)
        entries = record["entries"]
        if not 1 <= len(entries) <= 100:
            raise ValueError("invalid number of files")
        distinct = set()
        for key, f in entries.items():
            validate_protection(f)
            path, version = f["path"], f["generation"]
            canonical = comparison_path(path)
            self.validate_identity(key, f)
            if (not selection_path(self.lib, path) or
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
            if "manifestCleaned" in f:
                if type(f["manifestCleaned"]) is not bool or (f["manifestCleaned"] and f["status"] != "verified"):
                    raise ValueError("invalid manifest cleanup state")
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
                          "documentId":self.row(f)["id"] if "sha256" in f else "",
                          "stage":f["status"], "error":f.get("error",""), "retryable":f.get("retryable",False),
                          **recovery_details(f), **({"reasonCode": f["reasonCode"]} if f.get("reasonCode") else {})})
        failed = [f for f in files if f["status"] == "failed"]
        result = {"batchId":self.batch_id, "kind":KIND, "library":self.lib.id, "bu":self.lib.bu, "state":phase,
                  "files":files, "error":f"{len(failed)}件の資料を登録できませんでした。" if phase == "failed" else "",
                  "retryable":phase == "failed" and any(f["retryable"] for f in failed)}
        if result["retryable"] and all(f["resume"] in {"verifying", "importing"}
                                       for f in rows.values() if f.get("retryable")):
            result["recoveryAction"] = "verify"
        if phase == "failed" and any(f.get("reasonCode") == MANUAL_CONFIRMATION for f in failed):
            result.update(reasonCode=MANUAL_CONFIRMATION, error=MANUAL_MESSAGE)
        if phase not in {"failed","completed"}:
            result["dispatch"] = dispatch_view(record, self.clock())
        return result

    def write(self, record, version):
        public = self.public(record)
        retain_terminal_dispatch(record, public["state"])
        summary = {k:public[k] for k in ("batchId","kind","library","bu","state","retryable")}
        if public.get("reasonCode"):
            summary["reasonCode"] = public["reasonCode"]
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
                f.pop("finalCheckSince", None)
                f.pop("retryable")
                f.pop("error")
                f.pop("reasonCode", None)
                if f["status"] == "verifying":
                    f.pop("since", None)

    def manifest(self, f):
        row = self.row(f)
        data = encode_registration_manifest([row])
        return row, f"{self.base}/registrations/{self.batch_id}/{sha256(data).hexdigest()}/manifest.jsonl", data

    def import_targets(self, f):
        _, manifest_path, _ = self.manifest(f)
        return [(f["path"], f["generation"]), (manifest_path, f["manifestGeneration"])]

    def release_attempt(self, f):
        if f.get("holdingSources"):
            release_sources(self.storage, self.import_targets(f), f)

    def reserve(self, key, f):
        lock = path_reservation(self.lib, f["path"])
        marker = {"owner":self.owner, "existingBatch":self.batch_id, "fileId":key}
        MaterialUploadBatches.reserve_add(self.storage, self.cloud.storage.http, self.lib, lock, marker)

    def prepare_source(self, key, f):
        self.cloud.check_generation({"targetPath": f["path"]}, f["generation"])
        return self.cloud.hash_original(f)

    def check_registration(self, key, f, row):
        self.cloud.check_original_registration(f, row)

    @staticmethod
    def fail(f, error, *, retryable, resume, reason_code=None):
        f.update(status="failed", error=error, retryable=retryable, resume=resume)
        if reason_code:
            f["reasonCode"] = reason_code
        else:
            f.pop("reasonCode", None)

    def advance(self, worker, retry, lease_seconds, index_wait, job_lease=None):
        record, version = self.read()
        phase = state_of(record["entries"])
        if phase == "completed" or (phase == "failed" and not retry):
            return self.public(record)
        require_dispatch_worker(record, worker)
        lease = next_lease(record, job_lease, self.clock())
        if lease is None:
            return self.public(record)
        if phase == "failed":
            self.reset(record)
        self.index_directory(record)
        entries = record["entries"]
        active = [key for key,f in entries.items() if f["status"] in ACTIVE]
        if not active:
            return self.public(record)
        keys = list(entries)
        start = keys.index(record["cursor"]) + 1 if record.get("cursor") in entries else 0
        key = record.get("cursor") if record.get("lease") else None
        if key not in active:
            key = next(k for k in keys[start:] + keys[:start] if k in active)
        record.update(lease=lease, leaseUntil=self.clock()+lease_seconds, cursor=key)
        if not self.write(record, version):
            return self.public(self.read()[0])
        f = entries[key]
        try:
            self.step(record, key, f, worker, index_wait)
        except ImportProtectionUnavailable as exc:
            self.fail(f, str(exc), retryable=True, resume=f["status"])
        except ImportRejected as exc:
            self.fail(f, str(exc), retryable=True, resume="prepared")
        except (VersionConflict, UploadIssue) as exc:
            if f["status"] == "submitting":
                self.observe(f, unknown=True)
            elif f.get("uncertain") and isinstance(exc, VersionConflict):
                self.reconcile_conflict(f, str(exc), index_wait)
            else:
                retryable = isinstance(exc, MaterialPathConflict) or isinstance(exc, UploadIssue) and exc.status in (409,429,503)
                self.fail(f, str(exc), retryable=retryable, resume=f["status"],
                          reason_code=proof_reason_code(exc) if not retryable and isinstance(exc, VersionConflict) else None)
        except CLOUD_ERRORS:
            if f["status"] == "submitting":
                self.observe(f, unknown=True)
            else:
                self.fail(f, TRY_LATER, retryable=True, resume=f["status"])
        cleaned_manifests = []
        if state_of(entries) == "completed":
            self.check_batch(entries, index_wait)
            if state_of(entries) == "completed":
                for entry_key, entry in entries.items():
                    if entry["status"] == "verified" and not entry.get("holdingSources"):
                        _, manifest_path, _ = self.manifest(entry)
                        cleaned_manifests.append((entry_key, manifest_path, entry["manifestGeneration"]))
                        entry["manifestCleaned"] = True
        saved = save_progress(self, record, worker, finish=True)
        if cleaned_manifests and state_of(saved["entries"]) == "completed":
            confirmed = [
                (manifest_path, generation)
                for entry_key, manifest_path, generation in cleaned_manifests
                if saved["entries"].get(entry_key, {}).get("manifestCleaned") is True
            ]
            if confirmed:
                self._cleanup_manifests(confirmed)
        return self.public(saved)

    def _cleanup_manifests(self, targets):
        delete = getattr(self.storage, "delete_manifest", None)
        if delete is None:
            return
        for manifest_path, generation in dict.fromkeys(targets):
            try:
                delete(manifest_path, generation)
            except CLOUD_ERRORS as exc:
                logging.getLogger(__name__).warning(
                    "Could not delete temporary manifest %s (%s)", manifest_path, type(exc).__name__
                )

    def check_batch(self, entries, index_wait):
        # A file can change while another file in the same request waits for the index.
        # Revisit every member in this transition, before persisting the first completion.
        try:
            inventory = self.cloud.final_inventory()
        except CLOUD_ERRORS:
            inventory = None  # A failed listing follows the same bounded wait as an incomplete page.

        def check(cloud, entry):
            try:
                index_registration_output(self, entry, entry["path"], entry["generation"], storage=cloud.storage)
                _, manifest_path, _ = self.manifest(entry)
                row = self.row(entry)
                found = verified_now(cloud, entry["path"], entry["generation"], row, allow_self_parent=True,
                                     search_cursor=entry.setdefault("searchCursor", {}),
                                     manifest_versions=((manifest_path, entry["manifestGeneration"]),))
                listed = inventory is not None and inventory.confirms_registration(entry["path"], entry["generation"], row)
                if found and listed:
                    entry.pop("finalCheckSince", None)
                    return
                self.observe(entry)
                started = entry.setdefault("finalCheckSince", self.clock())
                if self.clock() - started >= index_wait:
                    self.fail(entry, "検索登録の一覧と検索結果への反映を待っています。この受付から再確認してください。",
                              retryable=True, resume="verifying")
            except VersionConflict as exc:
                entry.setdefault("since", self.clock())
                self.fail(entry, str(exc), retryable=False, resume="verifying", reason_code=proof_reason_code(exc))
            except CLOUD_ERRORS:
                entry.setdefault("since", self.clock())
                self.fail(entry, TRY_LATER, retryable=True, resume="verifying")

        if len(entries) == 1 or self.verification_cloud is None:
            for entry in entries.values():
                check(self.cloud, entry)
            return

        def verify(entry):
            with self.verification_cloud(self.lib) as cloud:
                check(cloud, entry)

        with ThreadPoolExecutor(max_workers=min(6, len(entries))) as pool:
            # Each worker owns an HTTP session and updates exactly one receipt row.
            list(pool.map(verify, entries.values()))

    def reconcile_conflict(self, f, message, index_wait):
        # The confirmed version can disappear while an unacknowledged import is
        # still running. Only observe the outcome. Never import either version
        # from this receipt once a conflict has been observed.
        f["conflict"] = message
        f["status"] = "verifying"
        f.setdefault("since", self.clock())
        try:
            resolved, _ = self.resolve_unknown(f)
        except (*CLOUD_ERRORS, VersionConflict):
            resolved = "unknown"
        if resolved in {"succeeded", "failed"}:
            self.fail(f, message, retryable=False, resume="verifying", reason_code="identity_conflict")
        elif self.clock() - f["since"] >= index_wait:
            self.fail(f, PENDING_MESSAGE if resolved == "pending" else MANUAL_MESSAGE,
                      retryable=True, resume="verifying",
                      reason_code=None if resolved == "pending" else MANUAL_CONFIRMATION)

    def resolve_unknown(self, f):
        _, path, _ = self.manifest(f)
        state, diagnostic = registration_import_result(self.cloud.index, f"gs://{self.lib.bucket}/{path}", f)
        if state in {"succeeded", "failed"}:
            self.release_attempt(f)
            f["uncertain"] = False
        return state, diagnostic

    def reset(self, record):
        self.retry(record)
        for f in record["entries"].values():
            if f["status"] == "verifying" and "since" not in f:
                f["since"] = self.clock()

    def observe(self, f, *, unknown=False):
        if not unknown or f["status"] != "importing":
            f.pop("operation", None)
        f.update(status="verifying", since=self.clock(), uncertain=unknown)

    def step(self, record, key, f, worker, index_wait):
        cloud = self.cloud
        status = f["status"]
        if not f.get("uncertain") and status not in {"submitting", "importing"}:
            index_registration_output(self, f, f["path"], f["generation"])
        if f.get("conflict") and f["conflict"] != parse_failure_guidance(self.row(f)["content"]["mimeType"]):
            self.reconcile_conflict(f, f["conflict"], index_wait)
            return
        if status == "prepared" and f.get("uncertain"):
            # Repair pre-upgrade retry receipts that resumed directly at import.
            self.observe(f, unknown=True)
            return
        if status == "submitting":
            # An intent was durable before the RPC, but its result was never saved.
            self.observe(f, unknown=True)
            return
        if status == "queued":
            self.reserve(key, f)
            checksum = self.prepare_source(key, f)
            # A queued file has not yet pinned a manifest, even on an older receipt.
            f["manifestFormat"] = 2
            row, manifest_path, data = self.manifest({**f, "sha256":checksum})
            self.check_registration(key, f, row)
            generation = cloud.write_manifest(manifest_path, data, self.batch_id)
            f.update(status="prepared", sha256=checksum, manifestGeneration=generation)
            return
        row, manifest_path, _ = self.manifest(f)
        if status == "prepared":
            self.release_attempt(f)
            self.reserve(key, f)
            verify_source_and_manifests(cloud, f["path"], f["generation"], ((manifest_path, f["manifestGeneration"]),))
            self.check_registration(key, f, row)
            if cloud.current_document(row, allow_self_parent=True):
                self.observe(f)
                return
            f["operation"] = submit_protected(self, record, f, "status", self.import_targets(f),
                                                manifest_path, worker)
            f.update(status="importing", uncertain=False)
            return
        if status == "importing":
            phase, diagnostic = cloud.index.operation(f["operation"])
            if phase == "waiting":
                return
            if phase != "missing":
                self.release_attempt(f)
            if phase == "failed":
                # The operation ended. A conflicting document found by the following
                # GET must not leave this path reserved as though it were still importing.
                f["status"] = "prepared"
                if (diagnostic or {}).get("parseFailure"):
                    try:
                        reason = confirmed_parse_failure(cloud, self.lib, f["path"], f["generation"], row,
                                                         diagnostic=diagnostic,
                                                         manifest_versions=((manifest_path, f["manifestGeneration"]),))
                    except CLOUD_ERRORS:
                        f["status"] = "importing"  # Finish recording this result before permitting another import.
                        raise
                    self.fail(f, reason, retryable=False, resume="prepared", reason_code="parse_failure")
                elif cloud.current_document(row, allow_self_parent=True):
                    self.observe(f)
                else:
                    reason = import_guidance((diagnostic or {}).get("category"))
                    self.fail(f, "RAG検索に登録できませんでした。" + reason, retryable=True, resume="prepared")
                return
            self.observe(f, unknown=phase == "missing")
            return
        uncertain = f.get("uncertain")
        if uncertain:
            state, diagnostic = self.resolve_unknown(f)
            if state == "unknown":
                approved = [(f["path"], f["generation"], row, f.setdefault("searchCursor", {}))]
                state, diagnostic = recover_registration(self, record, f, manifest_path, approved, worker)
                if state in {"succeeded", "failed"}:
                    self.release_attempt(f)
                    f["uncertain"] = False
            if state in {"pending", "unknown", "untrusted"}:
                if self.clock() - f["since"] >= index_wait:
                    self.fail(f, PENDING_MESSAGE if state == "pending" else MANUAL_MESSAGE,
                              retryable=True, resume="verifying",
                              reason_code=None if state == "pending" else MANUAL_CONFIRMATION)
                return
            if state == "failed" and (diagnostic or {}).get("parseFailure"):
                reason = confirmed_parse_failure(cloud, self.lib, f["path"], f["generation"], row, diagnostic=diagnostic,
                                                 manifest_versions=((manifest_path, f["manifestGeneration"]),))
                self.fail(f, reason, retryable=False, resume="prepared", reason_code="parse_failure")
                return
        visible = verified_now(cloud, f["path"], f["generation"], row, allow_self_parent=True,
                               search_cursor=f.setdefault("searchCursor", {}),
                               manifest_versions=((manifest_path, f["manifestGeneration"]),))
        expired = self.clock() - f["since"] >= index_wait
        if uncertain:
            if state == "failed" and not visible and not cloud.current_document(row, allow_self_parent=True):
                self.fail(f, "前の登録は終了しました。この資料の登録を再試行できます。",
                          retryable=True, resume="prepared")
                return
        if visible:
            f.update(status="verified", uncertain=False)
        elif expired:
            self.fail(f, "検索への反映を待っています。この受付から再確認してください。",
                      retryable=True, resume="verifying")


def released_existing_path(storage, lib, key, marker):
    """A peer can reclaim a reservation only after validating its owning receipt."""
    batch = str(UUID(marker["existingBatch"]))
    base = paths(lib, StoredOwner(marker["owner"]))
    record, _ = storage.receipt(f"{base}/registrations/{batch}.json")
    require_supported_registration(record)
    f = record["entries"][marker["fileId"]]
    if (record["kind"] != KIND or record["binding"] != fingerprint(base, batch, record["entries"].values())
            or str(uuid5(UUID(batch), f["path"])) != marker["fileId"] or path_reservation(lib, f["path"]) != key):
        raise ValueError("invalid existing source reservation")
    return file_registration_released(f)


def file_registration_released(entry):
    return not entry.get("holdingSources") and (entry["status"] == "verified" or (
        entry["status"] == "failed" and not entry.get("uncertain") and entry["resume"] not in {"submitting", "importing"}))
