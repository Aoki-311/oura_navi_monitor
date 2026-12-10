"""Durable, operator-scoped registration of confirmed uploads via metadata imports."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from hashlib import sha256
import logging
from math import isfinite
import re
from threading import Lock
from time import time
from uuid import UUID, uuid4

from app.domain.material_paths import check_new_source_reference, check_path_owners, citation_paths, comparison_path, destination
from app.domain.rag_diagnostics import import_guidance, parse_failure_guidance
from app.domain.rag_versions import SearchObservationPending, VersionConflict, digest
from app.material_registration_protocol import require_supported_registration
from app.repositories.material_catalog import CLOUD_ERRORS, authenticated_session
from app.services.material_admission import admit, recover_committed
from app.repositories.material_storage import ImportProtectionUnavailable
from app.repositories.material_registration import ImportRejected, RegistrationCloud
from app.services.existing_material_registrations import (
    KIND, ExistingRegistration, confirmed_parse_failure, file_registration_released,
    fingerprint, index_registration_output, recover_registration, registration_import_result, state_of,
)
from app.services.material_document_proof import proof_reason_code, verified_now
from app.services.material_dispatch import DispatchReceipts, dispatch_view, require_dispatch_worker, retain_terminal_dispatch, validate_dispatch
from app.services.material_import_holds import (
    LEASE_SECONDS, MANUAL_CONFIRMATION, MANUAL_MESSAGE, PENDING_MESSAGE, next_lease, recovery_details,
    release_sources, save_progress, submit_protected, validate_protection,
)
from app.services.material_manifests import build_registration_row, encode_registration_manifest, matches_confirmed_row
from app.services.material_upload_batches import MaterialUploadBatches, StoredOwner, UploadIssue, claim_workflow, paths


INDEX_WAIT = 900
PER_FILE = "uploaded_files"


def check_references(lib, sources, refs, item, row):
    ids = refs.get(item["targetPath"], set())
    if ids is None or ids - {row["id"]}:
        raise VersionConflict("この原本は別の文書IDで登録されています。登録内容を確認してください。")
    old = item.get("old")
    if not old:
        check_new_source_reference(refs, item["targetPath"])
    if old and refs.get(old["path"]) != {old["docId"]}:
        raise VersionConflict("旧資料の文書IDを一つに特定できません。旧資料を選び直してください。")
    allowed = {(item["targetPath"], row["id"])}
    if old:
        allowed.add((old["path"], old["docId"]))
    keys = {comparison_path(item["targetPath"]), *citation_paths(lib, row["structData"])}
    check_path_owners(keys, sources, refs, {path for path, _ in allowed}, allowed)



def upload_path_released(record, file_id):
    require_supported_registration(record)
    if record.get("kind") == PER_FILE:
        if file_id in record["excluded"]:
            return True
        return file_registration_released(record["entries"][file_id])
    entry = record["entries"][file_id]
    if record["phase"] == "completed" or entry["status"] == "blocked":
        return True
    if record.get("holdingSources") or record.get("unknown") or record["phase"] in {"submitting", "importing"}:
        # A partial retry's manifest never writes a document outside its attempt.
        return file_id not in record.get("attemptIds", record["entries"]) and entry["status"] in {"verified", "conflict"}
    if record["phase"] == "failed":
        return record["resume"] not in {"submitting", "importing"}
    return entry["status"] == "conflict"


class RegistrationContext:
    def __init__(self, lib, actor, batch_id, cloud, clock=time):
        self.clock = clock
        self.lib = lib
        self.base = paths(lib, actor)
        self.owner = self.base.rsplit("/", 1)[1]
        self.batch_id = str(UUID(str(batch_id)))
        self.path = f"{self.base}/registrations/{self.batch_id}.json"
        self.cloud = cloud
        self.storage = cloud.storage
        upload_path = f"{self.base}/batches/{self.batch_id}.json"
        batch, _ = MaterialUploadBatches._read(self.storage, upload_path, lib, actor)
        if batch["state"] != "awaiting_confirmation":
            raise UploadIssue(409, "原本のアップロードが完了してから登録してください。")
        self.mode = batch["mode"]
        self.items = {row["fileId"]: row for row in batch["files"] if row["status"] == "uploaded"}
        self.binding = digest([self.base, self.batch_id, list(self.items.values())])

    def read(self):
        record, version = self.storage.receipt(self.path)
        if record is not None:
            try:
                self.validate(record)
                if record.get("kind") == PER_FILE:
                    return record, version
                # Old workers persisted a permanent batch failure when one source changed
                # after a lost ACK. Its original import must still be observed.
                if record["phase"] == "failed" and record.get("unknown") and record["resume"] in {"verifying", "submit"}:
                    record.update(resume="verifying", retryable=True)
                if record["phase"] == "submit" and record.get("unknown"):
                    record.update(phase="verifying", recheckAcknowledgement=True)
                    record.setdefault("observeSince", self.clock())
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                raise VersionConflict("登録履歴とアップロード内容が一致しません。") from exc
        return record, version

    def validate(self, record):
        require_supported_registration(record)
        if record.get("kind") == PER_FILE:
            UploadedFiles(self).validate(record)
            return
        validate_dispatch(record)
        validate_protection(record)
        entries = record["entries"]
        phases = {"preparing", "submit", "submitting", "importing", "verifying", "failed", "completed"}
        if (record["binding"] != self.binding or not isinstance(entries, dict) or entries.keys() != self.items.keys()
                or record["phase"] not in phases):
            raise ValueError("receipt scope")
        accepted = []
        for key, entry in entries.items():
            status = entry["status"]
            if status == "blocked":
                if set(entry) != {"status", "error"} or not isinstance(entry["error"], str):
                    raise ValueError("blocked file")
                continue
            accepted.append(key)
            if status == "conflict" and (not isinstance(entry.get("error"), str) or not entry["error"]):
                raise ValueError("invalid file conflict")
            if status not in {"pending", "prepared", "verified", "conflict"}:
                raise ValueError("unknown file state")
            item = self.items[key]
            old = item.get("old")
            # Rebuild the expected row from the scoped upload. The live old
            # document, including its ACL, is checked in preview and submit.
            old_ref = ({"id": old["docId"], "content": {"uri": f"gs://{self.lib.bucket}/{old['path']}"}}
                       if old else None)
            generation = item["generation"] if not old else None
            expected = build_registration_row(self.lib, item, item["targetPath"], old_ref, source_generation=generation)
            if not matches_confirmed_row(expected, entry["row"]):
                raise ValueError("untrusted document metadata")
            if status != "pending" and not re.fullmatch(r"[1-9][0-9]{0,19}", entry.get("generation", "")):
                raise ValueError("invalid generation")
        if not accepted or record.get("selection") != digest(sorted(accepted)):
            raise ValueError("confirmed selection changed")
        attempt = record.get("attemptIds", accepted)
        if not isinstance(attempt, list) or not attempt or len(set(attempt)) != len(attempt) or set(attempt) - set(accepted):
            raise ValueError("invalid attempt scope")
        for key in accepted:
            prior = entries[key].get("priorManifest")
            if prior is not None:
                keys = prior["fileIds"]
                if (not isinstance(keys, list) or key not in keys or len(set(keys)) != len(keys)
                        or set(keys) - set(accepted) or not re.fullmatch(r"[1-9][0-9]{0,19}", prior["generation"])):
                    raise ValueError("invalid prior manifest scope")
        phase = record["phase"]
        if phase == "failed":
            phase = record["resume"]
            if phase not in phases - {"failed","completed","submitting"} or type(record["retryable"]) is not bool:
                raise ValueError("invalid retry stage")
        if phase != "preparing" and (any(entries[k]["status"] == "pending" for k in accepted)
                or not re.fullmatch(r"[1-9][0-9]{0,19}", record.get("manifestGeneration", ""))):
            raise ValueError("incomplete inputs")
        if phase == "completed" and any(entries[k]["status"] != "verified" for k in accepted):
            raise ValueError("incomplete confirmation")
        if phase == "importing" and not self.cloud.index.valid_operation(record.get("operation")):
            raise ValueError("operation scope")
        if "lease" in record or "leaseUntil" in record:
            UUID(record["lease"])
            if not isfinite(record["leaseUntil"]) or record["leaseUntil"] < 0:
                raise ValueError("invalid lease")
        if phase == "verifying" and not isfinite(record["observeSince"]):
            raise ValueError("invalid observation time")
        if "manifestCleaned" in record:
            if type(record["manifestCleaned"]) is not bool or (record["manifestCleaned"] and record["phase"] != "completed"):
                raise ValueError("invalid manifest cleanup state")

    def write(self, record, version):
        if record.get("kind") == PER_FILE:
            return UploadedFiles(self).write(record, version)
        retain_terminal_dispatch(record, record["phase"])
        return self.storage.save_receipt(self.path, record, version, {
            "batchId": self.batch_id, "state": record["phase"], "library": self.lib.id,
        })

    def public(self, record):
        if record.get("kind") == PER_FILE:
            return UploadedFiles(self).public(record)
        phase = record["phase"]
        launch = ({"dispatch": dispatch_view(record, self.clock())}
                  if phase not in {"completed", "failed", "not_started"} else {})
        if phase == "failed" and record.get("retryable") and record["resume"] in {"verifying", "importing"}:
            launch["recoveryAction"] = "verify"
        if record.get("reasonCode") == MANUAL_CONFIRMATION:
            launch["reasonCode"] = MANUAL_CONFIRMATION
        attempted = record.get("attemptIds", record["entries"])
        files = []
        for key, entry in record["entries"].items():
            status = "failed" if entry["status"] == "conflict" else entry["status"]
            error = entry.get("error", "")
            recovery = recovery_details(record) if key in attempted and status != "blocked" else {}
            retryable = phase == "failed" and record["retryable"] and status not in {"failed", "blocked", "verified"}
            if entry.get("reasonCode"):
                recovery["reasonCode"] = entry["reasonCode"]
            if recovery.get("reasonCode") == MANUAL_CONFIRMATION:
                status, error, retryable = "failed", MANUAL_MESSAGE, True
            item = self.items[key]
            files.append({"fileId": key, "path": destination(item["targetPath"], item.get("old")),
                          "status": status, "error": error, "retryable": retryable, **recovery})
        return {**launch, "batchId": self.batch_id, "library": self.lib.id, "bu": self.lib.bu,
                "state": "importing" if phase in {"submit","submitting"} else phase,
                "files": files,
                "error": record.get("error", ""), "retryable": phase == "failed" and record.get("retryable", False)}

    def import_targets(self, record):
        keys = record.get("attemptIds", [k for k,e in record["entries"].items() if e["status"] != "blocked"])
        path, _ = self.manifest(record)
        return [(self.items[key]["targetPath"], record["entries"][key]["generation"]) for key in keys] + [
            (path, record["manifestGeneration"])]

    def release_attempt(self, record):
        if record.get("holdingSources"):
            release_sources(self.storage, self.import_targets(record), record)

    def manifest(self, record):
        keys = record.get("attemptIds", [k for k,e in record["entries"].items() if e["status"] != "blocked"])
        rows = [record["entries"][key]["row"] for key in keys]
        data = encode_registration_manifest(rows)
        path = f"{self.base}/registrations/{self.batch_id}/{sha256(data).hexdigest()}/manifest.jsonl"
        return path, data

    def manifest_version(self, record, key):
        if key in record.get("attemptIds", record["entries"]):
            return self.manifest(record)[0], record["manifestGeneration"]
        prior = record["entries"][key].get("priorManifest")
        if prior:
            return self.manifest({**record, "attemptIds": prior["fileIds"]})[0], prior["generation"]
        # An older partial receipt may only identify the last subset submitted.
        # Its manifest cannot prove a sibling omitted from that subset.
        return None, None


class UploadedFiles(ExistingRegistration):
    """One consent, independently recoverable manifests and operations for each new original."""

    def __init__(self, upload, verification_cloud=None):
        super().__init__(upload.lib, StoredOwner(upload.owner), upload.batch_id, upload.cloud, upload.clock,
                         verification_cloud=verification_cloud)
        self.upload = upload

    def new(self, preview):
        entries, excluded = {}, {}
        for key, source in preview["entries"].items():
            if source["status"] == "blocked":
                excluded[key] = source
                continue
            item = self.upload.items[key]
            entries[key] = {"path": item["targetPath"], "generation": item["generation"], "size": item["size"],
                            "sha256": item["sha256"], "row": source["row"], "status": "queued", "manifestFormat": 2}
        record = {"kind": PER_FILE, "parseDiagnostics": True, "binding": self.upload.binding, "selection": digest(sorted(entries)),
                  "entries": entries, "excluded": excluded}
        self.validate(record)
        return record

    def validate_scope(self, record):
        entries, excluded = record["entries"], record["excluded"]
        if (self.upload.mode != "add" or record["kind"] != PER_FILE or record["binding"] != self.upload.binding
                or entries.keys() & excluded.keys() or entries.keys() | excluded.keys() != self.upload.items.keys()
                or record["selection"] != digest(sorted(entries))):
            raise ValueError("invalid upload confirmation")
        for entry in excluded.values():
            if set(entry) != {"status", "error"} or entry["status"] != "blocked" or not isinstance(entry["error"], str):
                raise ValueError("invalid excluded upload")

    def validate_identity(self, key, entry):
        item = self.upload.items[key]
        if (entry["path"], entry["generation"], entry["size"], entry["sha256"]) != (
                item["targetPath"], item["generation"], item["size"], item["sha256"]):
            raise ValueError("changed upload")
        row = build_registration_row(self.lib, item, item["targetPath"], source_generation=item["generation"])
        if not matches_confirmed_row(row, entry["row"]):
            raise ValueError("changed upload metadata")

    def row(self, entry):
        return entry["row"]

    def reserve(self, key, entry):
        self.cloud.reserve_uploaded_registration(self.upload.items[key], self.batch_id, self.owner)

    def prepare_source(self, key, entry):
        generation = self.cloud.prepare(self.upload.items[key], self.batch_id, self.owner, self.row(entry))
        if generation != entry["generation"]:
            raise VersionConflict("原本が確認時の版から変わりました。フォルダで選び直してください。")
        return entry["sha256"]

    def check_registration(self, key, entry, row):
        item = self.upload.items[key]
        self.cloud.check_file(item, self.batch_id, self.owner)
        if not matches_confirmed_row(self.cloud.row(item), row):
            raise VersionConflict("登録前のメタデータが確認時と異なります。")
        check_references(self.lib, self.cloud.source_paths(), self.cloud.references(), item, row)
        self.cloud.current_document(row, allow_self_parent=True)

    def public(self, record):
        view = super().public(record)
        # The browser must keep using the upload's own receipt and upload history.
        view["kind"] = PER_FILE
        by_id = {row["fileId"]: row for row in view["files"]}
        by_id.update({key: {"fileId": key, "path": self.upload.items[key]["targetPath"], **entry}
                      for key, entry in record["excluded"].items()})
        view["files"] = [by_id[key] for key in self.upload.items]
        return view

    def write(self, record, version):
        phase = state_of(record["entries"])
        retain_terminal_dispatch(record, phase)
        return self.storage.save_receipt(self.path, record, version,
                                         {"batchId": self.batch_id, "state": phase, "library": self.lib.id})


class MaterialRegistrations(DispatchReceipts):
    def __init__(self, sessions=authenticated_session, cloud_factory=RegistrationCloud, clock=time, *,
                 originals_only=False, allow_replacement_uploads=True, for_job=False, catalog=None):
        self.sessions = sessions
        self.cloud_factory = cloud_factory
        self.catalog = catalog
        self.clock = clock
        self.originals_only = originals_only
        self.allow_replacement_uploads = allow_replacement_uploads
        self._job_lease = str(uuid4()) if for_job else None
        self._step_lock = Lock() if for_job else nullcontext()

    @contextmanager
    def verification_cloud(self, lib):
        with self.sessions() as http:
            yield self.cloud_factory(http, lib)

    @contextmanager
    def context(self, lib, actor, batch_id):
        with self.receipt_context(lib, actor, batch_id, publish=True) as (ctx, _):
            yield ctx

    @contextmanager
    def receipt_context(self, lib, actor, batch_id, *, publish):
        with self.sessions() as http:
            cloud = self.cloud_factory(http, lib)
            existing = ExistingRegistration(lib, actor, batch_id, cloud, self.clock,
                                            verification_cloud=self.verification_cloud)
            record, _ = cloud.storage.receipt(existing.path)
            if record is None:
                record = recover_committed(cloud, lib, actor, batch_id, publish=publish)
            if record is not None:
                require_supported_registration(record)
            if record and record.get("kind") == KIND:
                yield existing, record
            elif self.originals_only:
                raise UploadIssue(404, "このライブラリに既存原本の登録受付が見つかりません。")
            else:
                ctx = RegistrationContext(lib, actor, batch_id, cloud, self.clock)
                if ctx.mode == "replace" and not self.allow_replacement_uploads:
                    raise UploadIssue(409, "この環境では差し替え用の資料をRAG検索に登録できません。")
                if record and record.get("kind") == PER_FILE:
                    yield UploadedFiles(ctx, self.verification_cloud), record
                else:
                    yield ctx, record

    @contextmanager
    def dispatch_context(self, lib, actor, batch_id):
        with self.context(lib, actor, batch_id) as ctx:
            yield ctx.read, ctx.write, ctx.public

    def confirm_existing(self, lib, actor, batch_id, files, *, before_accept=None):
        with self.sessions() as http:
            cloud = self.cloud_factory(http, lib)
            ctx = ExistingRegistration(lib, actor, batch_id, cloud, self.clock, verification_cloud=self.verification_cloud)
            selection = fingerprint(ctx.base, ctx.batch_id, files)
            record, _ = cloud.storage.receipt(ctx.path)
            if record is None:
                record = recover_committed(cloud, lib, actor, batch_id)
            if record is not None:
                require_supported_registration(record)
                if record.get("kind") != KIND or record.get("binding") != selection:
                    raise UploadIssue(409, "この受付は別の資料に使用されています。元の受付内容を確認してください。")
                ctx.validate(record)
            else:
                if cloud.storage.metadata(f"{ctx.base}/batches/{ctx.batch_id}.json"):
                    raise UploadIssue(409, "この受付番号は別のアップロードで使用されています。")
                try:
                    checked = cloud.original_selection(files, sessions=self.sessions)
                except VersionConflict as exc:
                    raise UploadIssue(409, str(exc)) from exc
                record = ctx.new(checked.values())
                if before_accept:
                    before_accept()
                record["admissionVersion"] = 1
                view, created = admit(ctx, record, [(key, entry["path"], entry["generation"])
                                                    for key, entry in record["entries"].items()])
                if created:
                    return view, True
        return self.get(lib, actor, batch_id), False

    def list_existing(self, lib, actor, page_token=""):
        prefix = paths(lib, actor) + "/registrations/"
        with self.sessions() as http:
            cloud = self.cloud_factory(http, lib)
            try:
                items, more = cloud.storage.recent_receipts(prefix, 20, page_token, kind=KIND)
            except ValueError as exc:
                raise UploadIssue(400, "登録履歴のページを選び直してください。") from exc
        receipts = []
        for name, summary in items:
            ident = str(UUID(summary["batchId"]))
            if name != prefix + ident + ".json" or summary["bu"] != lib.bu or summary["library"] != lib.id:
                raise VersionConflict("登録受付の履歴と資料庫が一致しません。")
            item = {key: summary[key] for key in ("batchId","bu","library","kind","state","fileCount",
                                                  "completedCount","failedCount","retryable","updatedAt","firstFilename")}
            if summary.get("reasonCode") == MANUAL_CONFIRMATION:
                item["reasonCode"] = MANUAL_CONFIRMATION
            receipts.append(item)
        return {"receipts": receipts, "nextPageToken": more}

    def map_items(self, ctx, entries, operation):
        # Each worker owns its HTTP session; do not share OAuth/request state across threads.
        def apply(pair):
            key, entry = pair
            with self.sessions() as http:
                return key, operation(self.cloud_factory(http, ctx.lib), ctx.items[key], entry)
        if len(entries) <= 1:
            return dict(apply(pair) for pair in entries.items())
        with ThreadPoolExecutor(max_workers=min(6, len(entries))) as pool:
            return dict(pool.map(apply, entries.items()))

    def preview(self, ctx):
        refs = ctx.cloud.references()
        sources = ctx.cloud.source_paths()

        def inspect(cloud, item, _):
            try:
                cloud.check_file(item, ctx.batch_id, ctx.owner)
                row = cloud.row(item)
                check_references(ctx.lib, sources, refs, item, row)
                cloud.current_document(row, allow_self_parent=ctx.mode == "add")
                return {"status": "pending", "row": row}
            except VersionConflict as exc:
                return {"status": "blocked", "error": str(exc)}
        entries = self.map_items(ctx, ctx.items, inspect)
        return {"binding": ctx.binding, "entries": entries, "phase": "not_started"}

    @staticmethod
    def historical_diagnostic(ctx, entry, manifest_path):
        index = ctx.cloud.index
        operation = entry.get("operation")
        if operation and index.valid_operation(operation):
            state, diagnostic = index.operation(operation)
            if state != "missing":
                return diagnostic if state == "failed" else None
        if entry.get("attemptToken"):
            uri = f"gs://{ctx.lib.bucket}/{manifest_path}"
            state, diagnostic = index.submission_result(uri, entry["attemptToken"], read_only=True)
            if state == "failed":
                return diagnostic
        return None

    def refresh_file_failures(self, ctx, record):
        changed = False
        for entry in record["entries"].values():
            if (entry["status"] == "failed" and entry["resume"] == "verifying"
                    and not entry["retryable"] and entry["error"] in SearchObservationPending.OLD_REASONS):
                entry.update(retryable=True, error="検索結果を確認できませんでした。この受付から再確認できます。")
                changed = True
            old_wait = entry["status"] == "verifying" and not record.get("parseDiagnostics")
            retryable = entry["status"] == "failed" and entry["retryable"] and entry["resume"] in {
                "verifying", "prepared", "importing",
            }
            if not (old_wait or retryable) or entry.get("uncertain") or entry.get("holdingSources"):
                continue
            row = ctx.row(entry)
            pins = ((ctx.manifest(entry)[1], entry["manifestGeneration"]),)
            try:
                reason = confirmed_parse_failure(ctx.cloud, ctx.lib, entry["path"], entry["generation"], row,
                                                 manifest_versions=pins)
                if not reason and (entry.get("operation") or entry.get("attemptToken")):
                    diag = self.historical_diagnostic(ctx, entry, ctx.manifest(entry)[1])
                    if (diag or {}).get("parseFailure"):
                        reason = confirmed_parse_failure(ctx.cloud, ctx.lib, entry["path"], entry["generation"],
                                                         row, diagnostic=diag, manifest_versions=pins)
            except (VersionConflict, *CLOUD_ERRORS):
                continue  # Keep the old result when attribution to this version cannot be established.
            if reason:
                ctx.fail(entry, reason, retryable=False, resume="prepared", reason_code="parse_failure")
                changed = True
        return changed

    def refresh_legacy_failures(self, ctx, record):
        repaired = False
        if record["phase"] == "verifying" or (record["phase"] == "failed" and record["resume"] == "verifying"):
            for entry in record["entries"].values():
                if entry["status"] == "conflict" and entry.get("error") in SearchObservationPending.OLD_REASONS:
                    entry.pop("error")
                    entry["status"] = "prepared"
                    repaired = True
            if repaired and record["phase"] == "failed":
                self.fail(record, "検索結果を確認できませんでした。この受付から再確認できます。",
                          retryable=True, resume="verifying")
        old_wait = record["phase"] == "verifying" and not record.get("parseDiagnostics")
        if ctx.mode != "add" or not (old_wait or record["phase"] == "failed" and record["retryable"]):
            return repaired
        reasons = {}
        try:
            if record.get("operation") or record.get("attemptToken"):
                diagnostic = self.historical_diagnostic(ctx, record, ctx.manifest(record)[0])
                reasons = self.legacy_parse_errors(ctx, record, diagnostic)
        except (VersionConflict, *CLOUD_ERRORS):
            pass
        for key, entry in record["entries"].items():
            if entry["status"] != "prepared" or key in reasons:
                continue
            try:
                reason = confirmed_parse_failure(ctx.cloud, ctx.lib, ctx.items[key]["targetPath"],
                                                 entry["generation"], entry["row"],
                                                 manifest_versions=(ctx.manifest_version(record, key),))
            except (VersionConflict, *CLOUD_ERRORS):
                continue
            if reason:
                reasons[key] = reason
        for key, reason in reasons.items():
            record["entries"][key].update(status="conflict", error=reason, reasonCode="parse_failure")
        if reasons and all(e["status"] in {"conflict", "verified", "blocked"} for e in record["entries"].values()):
            self.fail(record, next(iter(reasons.values())), retryable=False, resume="submit")
        return repaired or bool(reasons)

    def read_request(self, ctx, *, persist=True):
        # Earlier workers saved parsing failures as indexing waits. Reconcile only
        # those still waiting or retryable on access, using the receipt's generation.
        for _ in range(4):
            record, version = ctx.read()
            if not record or record.get("lease") or record.get("unknown") or record.get("holdingSources"):
                return record, version
            if record.get("kind") == PER_FILE and not isinstance(ctx, UploadedFiles):
                ctx = UploadedFiles(ctx)
            if isinstance(ctx, ExistingRegistration):
                changed = self.refresh_file_failures(ctx, record)
                if persist:
                    changed = ctx.index_directory(record) or changed
            else:
                changed = self.refresh_legacy_failures(ctx, record)
            if not changed or not persist:
                return record, version
            if ctx.write(record, version):
                return ctx.read()
        return ctx.read()

    def get_stored(self, lib, actor, batch_id, *, existing_only=False):
        """Read persisted registration receipt JSON from GCS without live Vertex AI Search probes."""
        with self.receipt_context(lib, actor, batch_id, publish=False) as (ctx, initial):
            record, _ = ctx.read()
            if record is None:
                record = initial
            if record and record.get("kind") == PER_FILE and not isinstance(ctx, UploadedFiles):
                ctx = UploadedFiles(ctx, self.verification_cloud)
            if record is None:
                return {"batchId": ctx.batch_id, "state": "not_started", "files": []}
            return ctx.public(record)

    def get(self, lib, actor, batch_id, *, existing_only=False, read_only=False):
        with self.receipt_context(lib, actor, batch_id, publish=not read_only) as (ctx, initial):
            record, _ = self.read_request(ctx, persist=not read_only)
            if record is None and read_only:
                record = initial  # A committed intake may still be waiting for publication.
            if record and record.get("kind") == PER_FILE and not isinstance(ctx, UploadedFiles):
                ctx = UploadedFiles(ctx, self.verification_cloud)
            if existing_only and record is None:
                entries = {key: {"status": "pending"} for key in ctx.items}
                return ctx.public({"phase": "not_started", "entries": entries})
            return self.observed_receipt(ctx, record) if record else ctx.public(self.preview(ctx))

    def observed_receipt(self, ctx, record):
        view = ctx.public(record)
        if getattr(ctx, "mode", "add") == "add":
            self.observe_files(ctx, record, view)
        return view

    def observe_files(self, ctx, record, view):
        """Present live per-file evidence without reopening any submitted import."""
        from app.services.material_registration_status import approved_manifest_version, approved_row, observe_approved

        def inspect(file):
            key = file["fileId"]
            entry = record["entries"][key]
            manifest = approved_row(ctx, record, key)
            if not manifest:
                return None
            generation = file.get("generation") or entry.get("generation")
            if not generation:
                return None
            pin = approved_manifest_version(ctx, record, key)
            with self.verification_cloud(ctx.lib) as cloud:
                return observe_approved(cloud, ctx.lib, file["path"], generation, manifest,
                                        entry.get("searchCursor"), in_flight=file["status"] != "verified",
                                        read_inventory=read_inventory, manifest_versions=(pin,) if pin else (),
                                        check_successor=file["status"] == "verified")

        # Legacy batches keep their files "prepared" while polling the import.
        # A failed legacy receipt can also predate structured reasons. Project a
        # proven mismatch on read without retrying or rewriting that receipt.
        observed = [f for f in view["files"] if f["status"] in {"verified", "importing", "verifying", "prepared"}
                    or f.get("stage") == "prepared"
                    or f["status"] == "failed" and f.get("reasonCode") in {None, MANUAL_CONFIRMATION, "parse_failure"}]
        if not observed:
            return
        # Read the cached inventory only after the approved inputs have matched.
        # A failed Vertex listing cannot hide a conclusive Storage mismatch.
        read_inventory = (lambda: self.catalog.observation_inventory(ctx.lib)) if self.catalog is not None else None
        changed = False
        with ThreadPoolExecutor(max_workers=min(6, len(observed))) as workers:
            for file, result in zip(observed, workers.map(inspect, observed)):
                if not result:
                    continue
                status = result["registrationStatus"]
                if status == "superseded":
                    file["supersededBy"] = result["supersededBy"]
                    continue
                if status == "registered" or (status == "waiting" and file["status"] != "verified"):
                    continue
                waiting = status == "waiting"
                # A receipt with an unacknowledged import may still need a verify-only
                # retry to settle its holds. Never enable a new submission from this view.
                can_verify = file["retryable"] and view.get("recoveryAction") == "verify" and bool(file.get("recoveryNote"))
                observation = {"status": "verifying" if waiting else "failed", "error": result["reason"], "retryable": can_verify}
                if result.get("reasonCode"):
                    observation["reasonCode"] = result["reasonCode"]
                if any(file.get(key) != value for key, value in observation.items()):
                    file.update(observation)
                    changed = True
        if changed and view["state"] == "completed":
            view.update(observationOnly=True, retryable=False)
            view["state"] = "failed" if any(f["status"] == "failed" for f in observed) else "verifying"
        elif changed and all(f["status"] in {"blocked", "failed", "verified"} for f in view["files"]):
            view["state"] = "failed"
            view["retryable"] = any(f.get("retryable") for f in view["files"])
            if not view["retryable"]:
                view["observationOnly"] = True

    def get_owner(self, lib, owner_digest, batch_id):
        return self.get(lib, StoredOwner(owner_digest), batch_id)

    def confirm(self, lib, actor, batch_id, file_ids):
        record, _ = self.accept_once(lib, actor, batch_id, file_ids)
        return record

    def accept_once(self, lib, actor, batch_id, file_ids, *, before_accept=None, allow_new_replacement=True):
        """Only the request that persists the consent should dispatch the initial Job."""
        with self.context(lib, actor, batch_id) as ctx:
            for _ in range(4):
                if isinstance(ctx, UploadedFiles):
                    record, _ = ctx.read()
                    if sorted(str(key) for key in file_ids) != sorted(record["entries"]):
                        raise UploadIssue(409, "登録対象が変わりました。件数とファイルを再確認してください。")
                    break
                if isinstance(ctx, ExistingRegistration):
                    raise UploadIssue(409, "保存済み原本の登録受付とアップロードの受付が異なります。")
                saved, version = ctx.read()
                if saved is None and ctx.mode == "replace" and not allow_new_replacement:
                    raise UploadIssue(409, "差し替えの対象を確認し、差し替え画面から開始してください。")
                record = saved or self.preview(ctx)
                allowed = sorted(key for key, entry in record["entries"].items() if entry["status"] != "blocked")
                if not allowed or sorted(str(key) for key in file_ids) != allowed:
                    raise UploadIssue(409, "登録対象が変わりました。件数とファイルを再確認してください。")
                if saved:
                    break
                if before_accept is not None:
                    before_accept()
                if ctx.mode == "replace":
                    claim_workflow(ctx.storage, lib, actor, batch_id, "registration")
                if ctx.mode == "add" and len(allowed) > 1:
                    batch = UploadedFiles(ctx, self.verification_cloud)
                    record = batch.new(record)
                    record["admissionVersion"] = 1
                    view, created = admit(batch, record, [(key, entry["path"], entry["generation"])
                                                          for key, entry in record["entries"].items()])
                elif ctx.mode == "add":
                    record.update(phase="preparing", parseDiagnostics=True, selection=digest(allowed))
                    record["admissionVersion"] = 1
                    view, created = admit(ctx, record, [(key, ctx.items[key]["targetPath"], ctx.items[key]["generation"])
                                                        for key in allowed])
                else:
                    record.update(phase="preparing", parseDiagnostics=True, selection=digest(allowed))
                    if ctx.write(record, version):
                        return ctx.public(record), True
                    continue
                if created:
                    return view, True
                break
            else:
                raise UploadIssue(503, "登録の受付状況を再確認してください。")
        return self.get(lib, actor, batch_id), False

    def reset_failure(self, record):
        record["phase"] = record.pop("resume")
        record.pop("error", None)
        record.pop("reasonCode", None)
        record["retryable"] = False
        record["observeSince"] = self.clock()
        if record.get("unknown"):
            record["recheckAcknowledgement"] = True

    def request_retry(self, lib, actor, batch_id):
        record, _ = self.retry_once(lib, actor, batch_id)
        return record

    def retry_once(self, lib, actor, batch_id):
        with self.context(lib, actor, batch_id) as ctx:
            for _ in range(4):
                record, version = self.read_request(ctx)
                if not record:
                    raise UploadIssue(409, "RAG検索への登録を確認してください。")
                if record.get("kind") == PER_FILE and not isinstance(ctx, UploadedFiles):
                    ctx = UploadedFiles(ctx, self.verification_cloud)
                view = self.observed_receipt(ctx, record)
                if view.get("observationOnly") or view["state"] != "failed" or not view["retryable"]:
                    return view, False
                if isinstance(ctx, ExistingRegistration):
                    ctx.reset(record)
                else:
                    self.reset_failure(record)
                if ctx.write(record, version):
                    return ctx.public(record), True
        raise UploadIssue(503, "登録の受付状況を再確認してください。")

    def advance_owner(self, lib, owner_digest, batch_id, retry=False, *, worker=None):
        return self.advance(lib, StoredOwner(owner_digest), batch_id, retry, worker=worker)

    def advance(self, lib, actor, batch_id, retry=False, *, worker=None):
        job_lease = self._job_lease if worker else None
        with self._step_lock, self.context(lib, actor, batch_id) as ctx:
            if retry:
                self.read_request(ctx)
            if isinstance(ctx, ExistingRegistration):
                return ctx.advance(worker, retry, LEASE_SECONDS, INDEX_WAIT, job_lease)
            record, version = ctx.read()
            if not record:
                raise UploadIssue(409, "登録するファイルを確認してから開始してください。")
            if record.get("kind") == PER_FILE:
                # The first confirmation may have completed between the context and receipt reads.
                return UploadedFiles(ctx, self.verification_cloud).advance(worker, retry, LEASE_SECONDS, INDEX_WAIT, job_lease)
            if record["phase"] == "completed" or (record["phase"] == "failed" and not retry):
                return ctx.public(record)
            require_dispatch_worker(record, worker)
            now = self.clock()
            lease = next_lease(record, job_lease, now)
            if lease is None:
                return ctx.public(record)
            if record["phase"] == "failed":
                if not record["retryable"]:
                    return ctx.public(record)
                self.reset_failure(record)
            if record["phase"] == "submitting":
                self.unknown_submission(record, now)
            record.update(lease=lease, leaseUntil=now + LEASE_SECONDS)
            if not ctx.write(record, version):
                return ctx.public(ctx.read()[0])
            try:
                self.step(ctx, record)
            except UploadIssue as exc:
                self.fail(record, str(exc), retryable=exc.status in (409, 429, 503))
            except ImportProtectionUnavailable as exc:
                self.fail(record, str(exc), retryable=True)
            except ImportRejected as exc:
                self.fail(record, str(exc), retryable=True, resume="submit")
            except VersionConflict as exc:
                if record["phase"] == "submitting":
                    self.unknown_submission(record, now)
                else:
                    self.fail(record, str(exc), retryable=False)
            except CLOUD_ERRORS:
                if record["phase"] == "submitting":
                    self.unknown_submission(record, now)
                else:
                    self.fail(record, "登録サービスと通信できませんでした。時間をおいて再開してください。",
                              retryable=True)
            saved = save_progress(ctx, record, worker, finish=True)
            if ctx.mode == "add" and saved.get("phase") == "completed" and saved.get("manifestCleaned"):
                self._cleanup_legacy_manifests(ctx, saved)
            return ctx.public(saved)

    @staticmethod
    def _cleanup_legacy_manifests(ctx, record):
        delete = getattr(ctx.storage, "delete_manifest", None)
        if delete is None:
            return
        targets = []
        if record.get("manifestGeneration"):
            targets.append((ctx.manifest(record)[0], record["manifestGeneration"]))
        for entry in record["entries"].values():
            prior = entry.get("priorManifest")
            if prior:
                targets.append((ctx.manifest({**record, "attemptIds": prior["fileIds"]})[0], prior["generation"]))
        for manifest_path, generation in dict.fromkeys(targets):
            try:
                delete(manifest_path, generation)
            except CLOUD_ERRORS as exc:
                logging.getLogger(__name__).warning(
                    "Could not delete temporary manifest %s (%s)", manifest_path, type(exc).__name__
                )

    @staticmethod
    def fail(record, message, *, retryable, resume=None):
        record.update(resume=resume or record["phase"], phase="failed", error=message, retryable=retryable)

    @staticmethod
    def unknown_submission(record, now):
        if record["phase"] != "importing":
            # Pre-upgrade submitting receipts could still contain the prior attempt's ID.
            record.pop("operation", None)
        record.update(phase="verifying", unknown=True, observeSince=now)

    def legacy_parse_errors(self, ctx, record, diagnostic):
        """Map errors from a legacy multi-row operation to the exact line of its frozen manifest."""
        if ctx.mode != "add" or not (diagnostic or {}).get("parseFailure"):
            return {}
        selected = record.get("attemptIds") or [key for key, e in record["entries"].items() if e["status"] != "blocked"]
        path, _ = ctx.manifest(record)
        manifest_sha = sha256(f"gs://{ctx.lib.bucket}/{path}".encode()).hexdigest()
        lines = {line for hashed_uri, line in diagnostic.get("parseFailureLines", []) if hashed_uri == manifest_sha}
        result = {}
        for line, key in enumerate(selected, 1):
            entry = record["entries"][key]
            attributed = len(selected) == 1 or line in lines
            if entry["status"] == "conflict":
                # A probe may already have seen the parser error. Persist the
                # corresponding operation evidence, but never override an ownership conflict.
                if not attributed or entry.get("error") != parse_failure_guidance(entry["row"]["content"]["mimeType"]):
                    continue
            reason = confirmed_parse_failure(ctx.cloud, ctx.lib, ctx.items[key]["targetPath"],
                                             entry["generation"], entry["row"], diagnostic=diagnostic if attributed else None,
                                             manifest_versions=(ctx.manifest_version(record, key),))
            if reason:
                result[key] = reason
        return result

    def step(self, ctx, record):
        entries = {k:v for k,v in record["entries"].items() if v["status"] != "blocked"}
        phase = record["phase"]
        if ctx.mode == "add" and phase in {"preparing", "verifying"} and not record.get("unknown"):
            for key, entry in entries.items():
                item = ctx.items[key]
                index_registration_output(ctx, entry, item["targetPath"], item["generation"])
        if phase == "preparing":
            pending = {k:v for k,v in entries.items() if v["status"] == "pending"}
            # Read at most one original (30 MiB) into memory per advance.
            if pending:
                key, entry = next(iter(pending.items()))
                entry["generation"] = ctx.cloud.prepare(ctx.items[key], ctx.batch_id, ctx.owner, entry["row"])
                entry["status"] = "prepared"
            if all(e["status"] == "prepared" for e in entries.values()):
                path, data = ctx.manifest(record)
                record["manifestGeneration"] = ctx.cloud.write_manifest(path, data, ctx.batch_id)
                record["phase"] = "submit"
            return
        if phase == "submit":
            # A previous worker may have stopped between pinning and persisting
            # its submission intent. This phase proves it had not sent the RPC.
            ctx.release_attempt(record)
        path, _ = ctx.manifest(record)
        info = ctx.storage.metadata(path)
        manifest_current = info and str(info["generation"]) == record["manifestGeneration"]
        if not manifest_current:
            reason = "確認した manifest が変更されています。登録内容を確認してください。"
            # Observe the running operation even if the manifest changed externally.
            # Stopping before resolving its receipt could strand its protected files.
            for key in record.get("attemptIds", entries):
                entries[key].update(status="conflict", error=reason, reasonCode="identity_conflict")
            if phase == "submit":
                raise VersionConflict(reason)

        if phase == "submit":
            entries = {key: entry for key, entry in entries.items() if entry["status"] != "conflict"}
            if ctx.mode == "add":
                for key in sorted(entries):
                    ctx.cloud.reserve_uploaded_registration(ctx.items[key], ctx.batch_id, ctx.owner)
            refs = ctx.cloud.references()
            sources = ctx.cloud.source_paths()

            def check(cloud, item, entry):
                cloud.check_file(item, ctx.batch_id, ctx.owner)
                cloud.check_generation(item, entry["generation"])
                if not matches_confirmed_row(cloud.row(item), entry["row"]):
                    raise VersionConflict("登録前のメタデータが確認時と異なります。")
                check_references(ctx.lib, sources, refs, item, entry["row"])
                return cloud.current_document(entry["row"], allow_self_parent=ctx.mode == "add")
            present = self.map_items(ctx, entries, check)
            missing = [key for key, exists in present.items() if not exists]
            if not missing:
                record.update(phase="verifying", observeSince=self.clock(), unknown=False)
                return
            prior_attempt = record.get("attemptIds", [k for k,e in record["entries"].items() if e["status"] != "blocked"])
            if set(missing) != set(prior_attempt):
                for key in set(prior_attempt) - set(missing):
                    record["entries"][key]["priorManifest"] = {
                        "fileIds": prior_attempt, "generation": record["manifestGeneration"],
                    }
                record["attemptIds"] = missing
                path, data = ctx.manifest(record)
                record["manifestGeneration"] = ctx.cloud.write_manifest(path, data, ctx.batch_id)
            launch = record.get("dispatch")
            worker = (launch["token"], launch["execution"]) if launch else None
            record["operation"] = submit_protected(ctx, record, record, "phase",
                                                    ctx.import_targets(record), path, worker)
            record.update(phase="importing", unknown=False)
            return
        if phase == "importing":
            state, diagnostic = ctx.cloud.index.operation(record["operation"])
            if state == "waiting":
                return
            if state == "missing":
                self.unknown_submission(record, self.clock())
                return
            ctx.release_attempt(record)
            if state == "failed":
                reasons = self.legacy_parse_errors(ctx, record, diagnostic) if manifest_current else {}
                for key, reason in reasons.items():
                    entries[key].update(status="conflict", error=reason, reasonCode="parse_failure")
                count = (diagnostic or {}).get("failureCount")
                if reasons and len(reasons) == len(entries):
                    self.fail(record, next(iter(reasons.values())), retryable=False, resume="submit")
                    return
                if reasons and count == len(reasons):
                    record.update(phase="verifying", observeSince=self.clock())
                    return
                message = "RAG検索に登録できませんでした。" + import_guidance((diagnostic or {}).get("category"))
                if count:
                    message += f" 未登録は {count} 件です。"
                self.fail(record, message, retryable=True, resume="submit")
                return
            record.update(phase="verifying", observeSince=self.clock())
            return
        if phase != "verifying":
            raise VersionConflict("登録の進捗を確認できません。")

        inventory = None

        def probe(cloud, item, entry):
            try:
                found = verified_now(cloud, item["targetPath"], entry["generation"], entry["row"],
                                     allow_self_parent=ctx.mode == "add", search_cursor=entry.setdefault("searchCursor", {}),
                                     manifest_versions=(ctx.manifest_version(record, item["fileId"]),))
                if inventory is not None:
                    listed = inventory.confirms_registration(item["targetPath"], entry["generation"], entry["row"])
                    found = found and listed
                return ("verified" if found else "prepared"), "", None
            except VersionConflict as exc:
                return "conflict", str(exc), proof_reason_code(exc)

        def inspect(selected):
            for key, (status, reason, code) in self.map_items(ctx, selected, probe).items():
                entries[key]["status"] = status
                if reason:
                    entries[key].update(error=reason, reasonCode=code)

        outstanding = {k for k,v in entries.items() if v["status"] == "prepared"}
        keys = list(entries)
        start = keys.index(record["lastProbe"]) + 1 if record.get("lastProbe") in entries else 0
        window = [key for key in keys[start:] + keys[:start] if key in outstanding][:6]
        if window:
            record["lastProbe"] = window[-1]
            inspect({key: entries[key] for key in window})
        if all(e["status"] in {"verified", "conflict"} for e in entries.values()):
            verified = {key: entry for key, entry in entries.items() if entry["status"] == "verified"}
            if verified:
                if ctx.mode == "add":
                    inventory = ctx.cloud.final_inventory()
                inspect(verified)

        conflicts = [e["error"] for e in entries.values() if e["status"] == "conflict"]
        expired = self.clock() - record["observeSince"] >= INDEX_WAIT
        all_observed = all(e["status"] in {"verified", "conflict"} for e in entries.values())
        if record.get("unknown"):
            uri = f"gs://{ctx.lib.bucket}/{path}"
            if ctx.mode == "add" or all_observed or expired or conflicts or record.get("recheckAcknowledgement"):
                state, diagnostic = registration_import_result(ctx.cloud.index, uri, record)
                if state == "unknown" and ctx.mode == "add" and manifest_current and all_observed:
                    selected = record.get("attemptIds", list(entries))
                    launch = record.get("dispatch")
                    worker = (launch["token"], launch["execution"]) if launch else None
                    if all(entries[key]["status"] == "verified" or entries[key].get("error") ==
                           parse_failure_guidance(entries[key]["row"]["content"]["mimeType"]) for key in selected):
                        approved = [(ctx.items[key]["targetPath"], entries[key]["generation"], entries[key]["row"],
                                     entries[key].setdefault("searchCursor", {})) for key in selected]
                        state, diagnostic = recover_registration(ctx, record, record, path, approved, worker)
                if state in {"pending", "unknown", "untrusted"}:
                    if expired:
                        self.fail(record, PENDING_MESSAGE if state == "pending" else MANUAL_MESSAGE,
                                  retryable=True, resume="verifying")
                        if state != "pending":
                            record["reasonCode"] = MANUAL_CONFIRMATION
                    return
                if state not in {"succeeded", "failed"}:
                    raise VersionConflict("前の登録結果を確認できません。")
                ctx.release_attempt(record)
                record["unknown"] = False
                record.pop("recheckAcknowledgement", None)
                if state == "failed" and (diagnostic or {}).get("parseFailure") and manifest_current:
                    reasons = self.legacy_parse_errors(ctx, record, diagnostic)
                    for key, reason in reasons.items():
                        entries[key].update(status="conflict", error=reason, reasonCode="parse_failure")
                    conflicts = [e["error"] for e in entries.values() if e["status"] == "conflict"]
                    all_observed = all(e["status"] in {"verified", "conflict"} for e in entries.values())
                    if reasons and diagnostic.get("failureCount") == len(reasons) and not all_observed:
                        return  # Keep checking the other successfully imported rows.
                if state == "failed" and not all_observed:
                    # Only an explicit retry may resubmit documents still absent.
                    self.fail(record, "前の登録は終了しました。未登録の資料を再試行できます。",
                              retryable=True, resume="submit")
                    return
            else:
                return
        if all_observed:
            if conflicts:
                self.fail(record, conflicts[0], retryable=False, resume="verifying")
            else:
                if ctx.mode == "add":
                    for key, entry in entries.items():
                        index_registration_output(ctx, entry, ctx.items[key]["targetPath"], entry["generation"])
                    if not record.get("holdingSources"):
                        record["manifestCleaned"] = True
                record.update(phase="completed", retryable=False)
        elif expired:
            self.fail(record, "検索への反映を待っています。少し時間をおいて再確認してください。",
                      retryable=True, resume="verifying")
