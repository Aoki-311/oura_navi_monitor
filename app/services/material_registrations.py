"""Durable, operator-scoped registration of confirmed uploads via one JSONL import."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
from math import isfinite
import re
from time import time
from uuid import UUID, uuid4

from app.domain.material_paths import check_path_owners, citation_paths, comparison_path, destination
from app.domain.rag_diagnostics import import_guidance
from app.domain.rag_versions import VersionConflict, digest
from app.repositories.material_catalog import CLOUD_ERRORS, authenticated_session
from app.repositories.material_registration import ImportRejected, RegistrationCloud
from app.services.existing_material_registrations import KIND, ExistingRegistration, fingerprint
from app.services.material_dispatch import DispatchReceipts, dispatch_view, require_dispatch_worker, validate_dispatch
from app.services.material_manifests import build_registration_row, encode_registration_manifest, matches_confirmed_row
from app.services.material_upload_batches import MaterialUploadBatches, StoredOwner, UploadIssue, claim_workflow, paths


INDEX_WAIT = 900
LEASE_SECONDS = 600


def check_references(lib, sources, refs, item, row):
    ids = refs.get(item["targetPath"], set())
    if ids is None or ids - {row["id"]}:
        raise VersionConflict("この原本は別の文書IDで登録されています。登録内容を確認してください。")
    old = item.get("old")
    if old and refs.get(old["path"]) != {old["docId"]}:
        raise VersionConflict("旧資料の文書IDを一つに特定できません。旧資料を選び直してください。")
    allowed = {(item["targetPath"], row["id"])}
    if old:
        allowed.add((old["path"], old["docId"]))
    keys = {comparison_path(item["targetPath"]), *citation_paths(lib, row["structData"])}
    check_path_owners(keys, sources, refs, {path for path, _ in allowed}, allowed)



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
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                raise VersionConflict("登録履歴とアップロード内容が一致しません。") from exc
        return record, version

    def validate(self, record):
        validate_dispatch(record)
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
            if status not in {"pending", "prepared", "verified"}:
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

    def write(self, record, version):
        if record["phase"] in {"completed", "failed"}:
            record.pop("dispatch", None)
        return self.storage.save_receipt(self.path, record, version, {
            "batchId": self.batch_id, "state": record["phase"], "library": self.lib.id,
        })

    def public(self, record):
        phase = record["phase"]
        launch = ({"dispatch": dispatch_view(record, self.clock())}
                  if phase not in {"completed", "failed", "not_started"} else {})
        return {**launch, "batchId": self.batch_id, "library": self.lib.id, "bu": self.lib.bu,
                "state": "importing" if phase in {"submit","submitting"} else phase,
                "files": [{"fileId": key, "path": destination(self.items[key]["targetPath"], self.items[key].get("old")), "status": value["status"],
                           "error": value.get("error", "")} for key, value in record["entries"].items()],
                "error": record.get("error", ""), "retryable": phase == "failed" and record.get("retryable", False)}

    def manifest(self, record):
        keys = record.get("attemptIds", [k for k,e in record["entries"].items() if e["status"] != "blocked"])
        rows = [record["entries"][key]["row"] for key in keys]
        data = encode_registration_manifest(rows)
        path = f"{self.base}/registrations/{self.batch_id}/{sha256(data).hexdigest()}/manifest.jsonl"
        return path, data


class MaterialRegistrations(DispatchReceipts):
    def __init__(self, sessions=authenticated_session, cloud_factory=RegistrationCloud, clock=time, *,
                 originals_only=False, allow_replacement_uploads=True):
        self.sessions = sessions
        self.cloud_factory = cloud_factory
        self.clock = clock
        self.originals_only = originals_only
        self.allow_replacement_uploads = allow_replacement_uploads

    @contextmanager
    def context(self, lib, actor, batch_id):
        with self.sessions() as http:
            cloud = self.cloud_factory(http, lib)
            existing = ExistingRegistration(lib, actor, batch_id, cloud, self.clock)
            record, _ = cloud.storage.receipt(existing.path)
            if record and record.get("kind") == KIND:
                yield existing
            elif self.originals_only:
                raise UploadIssue(404, "このライブラリに既存原本の登録受付が見つかりません。")
            else:
                ctx = RegistrationContext(lib, actor, batch_id, cloud, self.clock)
                if ctx.mode == "replace" and not self.allow_replacement_uploads:
                    raise UploadIssue(409, "この環境では差し替え用の資料をRAG検索に登録できません。")
                yield ctx

    @contextmanager
    def dispatch_context(self, lib, actor, batch_id):
        with self.context(lib, actor, batch_id) as ctx:
            yield ctx.read, ctx.write, ctx.public

    def confirm_existing(self, lib, actor, batch_id, files, *, before_accept=None):
        with self.sessions() as http:
            cloud = self.cloud_factory(http, lib)
            ctx = ExistingRegistration(lib, actor, batch_id, cloud, self.clock)
            selection = fingerprint(ctx.base, ctx.batch_id, files)
            for _ in range(4):
                record, version = cloud.storage.receipt(ctx.path)
                if record is not None:
                    if record.get("kind") != KIND or record.get("binding") != selection:
                        raise UploadIssue(409, "この受付は別の資料に使用されています。元の受付内容を確認してください。")
                    ctx.validate(record)
                    return ctx.public(record), False
                if cloud.storage.metadata(f"{ctx.base}/batches/{ctx.batch_id}.json"):
                    raise UploadIssue(409, "この受付番号は別のアップロードで使用されています。")
                try:
                    checked = cloud.original_selection(files)
                except VersionConflict as exc:
                    raise UploadIssue(409, str(exc)) from exc
                record = ctx.new(checked.values())
                if before_accept:
                    before_accept()
                if ctx.write(record, version):
                    return ctx.public(record), True
            raise UploadIssue(503, "登録受付の保存状況を確認できません。同じ画面から再試行してください。")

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
            receipts.append({key: summary[key] for key in ("batchId","bu","library","kind","state","fileCount",
                                                            "completedCount","failedCount","retryable","updatedAt","firstFilename")})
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
                cloud.current_document(row)  # Detect pre-existing IDs with conflicting metadata.
                return {"status": "pending", "row": row}
            except VersionConflict as exc:
                return {"status": "blocked", "error": str(exc)}
        entries = self.map_items(ctx, ctx.items, inspect)
        return {"binding": ctx.binding, "entries": entries, "phase": "not_started"}

    def get(self, lib, actor, batch_id, *, existing_only=False):
        with self.context(lib, actor, batch_id) as ctx:
            record, _ = ctx.read()
            if existing_only and record is None:
                entries = {key: {"status": "pending"} for key in ctx.items}
                return ctx.public({"phase": "not_started", "entries": entries})
            return ctx.public(record or self.preview(ctx))

    def get_owner(self, lib, owner_digest, batch_id):
        return self.get(lib, StoredOwner(owner_digest), batch_id)

    def confirm(self, lib, actor, batch_id, file_ids):
        record, _ = self.accept_once(lib, actor, batch_id, file_ids)
        return record

    def accept_once(self, lib, actor, batch_id, file_ids, *, before_accept=None, allow_new_replacement=True):
        """Only the request that persists the consent should dispatch the initial Job."""
        with self.context(lib, actor, batch_id) as ctx:
            for _ in range(4):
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
                    return ctx.public(saved), False
                if before_accept is not None:
                    before_accept()
                if ctx.mode == "replace":
                    claim_workflow(ctx.storage, lib, actor, batch_id, "registration")
                record.update(phase="preparing", selection=digest(allowed))
                if ctx.write(record, version):
                    return ctx.public(record), True
        raise UploadIssue(503, "登録の受付状況を再確認してください。")

    def reset_failure(self, record):
        record["phase"] = record.pop("resume")
        record.pop("error", None)
        record["retryable"] = False
        record["observeSince"] = self.clock()

    def request_retry(self, lib, actor, batch_id):
        record, _ = self.retry_once(lib, actor, batch_id)
        return record

    def retry_once(self, lib, actor, batch_id):
        with self.context(lib, actor, batch_id) as ctx:
            for _ in range(4):
                record, version = ctx.read()
                if not record:
                    raise UploadIssue(409, "RAG検索への登録を確認してください。")
                saved = ctx.public(record)
                if saved["state"] != "failed" or not saved["retryable"]:
                    return ctx.public(record), False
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
        with self.context(lib, actor, batch_id) as ctx:
            if isinstance(ctx, ExistingRegistration):
                return ctx.advance(worker, retry, LEASE_SECONDS, INDEX_WAIT)
            record, version = ctx.read()
            if not record:
                raise UploadIssue(409, "登録するファイルを確認してから開始してください。")
            if record["phase"] == "completed":
                return ctx.public(record)
            require_dispatch_worker(record, worker)
            now = self.clock()
            if record.get("leaseUntil", 0) > now:
                return ctx.public(record)
            if record["phase"] == "failed":
                if not retry or not record["retryable"]:
                    return ctx.public(record)
                self.reset_failure(record)
                # An explicit retry after an unknown acknowledgement may replay
                # only the exact frozen manifest and IDs, never new documents.
            if record["phase"] == "submitting":
                self.unknown_submission(record, now)
            lease = str(uuid4())
            record.update(lease=lease, leaseUntil=now + LEASE_SECONDS)
            if not ctx.write(record, version):
                return ctx.public(ctx.read()[0])
            try:
                self.step(ctx, record)
            except UploadIssue as exc:
                self.fail(record, str(exc), retryable=exc.status in (409, 429, 503))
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
            current, version = ctx.read()
            if current.get("lease") != lease:
                return ctx.public(current)
            require_dispatch_worker(current, worker)
            if current.get("dispatch"):
                record["dispatch"] = current["dispatch"]
            record.pop("lease", None)
            record.pop("leaseUntil", None)
            if not ctx.write(record, version):
                return ctx.public(ctx.read()[0])
            return ctx.public(record)

    @staticmethod
    def fail(record, message, *, retryable, resume=None):
        record.update(resume=resume or record["phase"], phase="failed", error=message, retryable=retryable)

    @staticmethod
    def unknown_submission(record, now):
        record.update(phase="verifying", unknown=True, observeSince=now)
        record.pop("operation", None)

    def step(self, ctx, record):
        entries = {k:v for k,v in record["entries"].items() if v["status"] != "blocked"}
        phase = record["phase"]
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
        path, _ = ctx.manifest(record)
        info = ctx.storage.metadata(path)
        if not info or str(info["generation"]) != record["manifestGeneration"]:
            raise VersionConflict("確認した manifest が変更されています。登録を停止しました。")

        if phase == "submit":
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
                return cloud.current_document(entry["row"])
            present = self.map_items(ctx, entries, check)
            missing = [key for key, exists in present.items() if not exists]
            if not missing:
                record.update(phase="verifying", observeSince=self.clock(), unknown=False)
                return
            if set(missing) != set(record.get("attemptIds", list(entries))):
                record["attemptIds"] = missing
                path, data = ctx.manifest(record)
                record["manifestGeneration"] = ctx.cloud.write_manifest(path, data, ctx.batch_id)
            # Persist the ambiguous window before dispatch. If the process dies
            # here, the next holder verifies the index before offering a retry.
            saved, version = ctx.read()
            if saved.get("lease") != record["lease"]:
                return
            launch = record.get("dispatch")
            require_dispatch_worker(saved, (launch["token"], launch["execution"]) if launch else None)
            if launch:
                record["dispatch"] = saved["dispatch"]
            record["phase"] = "submitting"
            if not ctx.write(record, version):
                return
            uri = f"gs://{ctx.lib.bucket}/{path}"
            record["operation"] = ctx.cloud.index.submit_manifest(uri)
            record.update(phase="importing", unknown=False)
            return
        if phase == "importing":
            state, diagnostic = ctx.cloud.index.operation(record["operation"])
            if state == "waiting":
                return
            if state == "missing":
                self.unknown_submission(record, self.clock())
                return
            if state == "failed":
                count = (diagnostic or {}).get("failureCount")
                message = "RAG検索に登録できませんでした。" + import_guidance((diagnostic or {}).get("category"))
                if count:
                    message += f" 未登録は {count} 件です。"
                self.fail(record, message, retryable=True, resume="submit")
                return
            record.update(phase="verifying", observeSince=self.clock())
            return
        if phase != "verifying":
            raise VersionConflict("登録の進捗を確認できません。")

        outstanding = dict((k, v) for k, v in entries.items() if v["status"] != "verified")
        keys = list(entries)
        start = keys.index(record["lastProbe"]) + 1 if record.get("lastProbe") in entries else 0
        window = [key for key in keys[start:] + keys[:start] if key in outstanding][:6]
        if window:
            record["lastProbe"] = window[-1]
        def visible(cloud, item, entry):
            cloud.check_generation(item, entry["generation"])
            return cloud.current_document(entry["row"]) and cloud.index.searchable(entry["row"])
        results = self.map_items(ctx, {key: entries[key] for key in window}, visible)
        for key, ok in results.items():
            if ok:
                entries[key]["status"] = "verified"
        if all(e["status"] == "verified" for e in entries.values()):
            # Earlier search probes may have run in previous calls. Verify the
            # original generations and indexed metadata still identify this batch.
            def still_current(cloud, item, entry):
                cloud.check_generation(item, entry["generation"])
                return cloud.current_document(entry["row"])
            for key, exists in self.map_items(ctx, entries, still_current).items():
                if not exists:
                    entries[key]["status"] = "prepared"
            if all(e["status"] == "verified" for e in entries.values()):
                record.update(phase="completed", retryable=False)
        elif self.clock() - record["observeSince"] >= INDEX_WAIT:
            if record.get("unknown"):
                self.fail(record, "受付結果が届かず、全件の検索登録を確認できません。同じ資料で再試行できます。",
                          retryable=True, resume="submit")
            else:
                self.fail(record, "検索への反映を待っています。少し時間をおいて再確認してください。",
                          retryable=True, resume="verifying")
