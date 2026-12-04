from datetime import datetime, timedelta, timezone
from uuid import uuid4
from urllib.parse import urlsplit

from app.domain.rag_diagnostics import exception_diagnostic, rpc_diagnostic
from app.domain.rag_versions import (
    LIBRARIES, SHAREPOINT_HOST, Replacement, VersionConflict, VersionPending,
    canonical_lcs_document, digest, ownership_status, replacement_metadata_supported,
)
from app.repositories.rag_versions import COMPLETE, FREE_SLOT, VertexLibrary


def matches(document, row, *, allowed_self_parent=None):
    if not document or not replacement_metadata_supported(document, allowed_self_parent=allowed_self_parent):
        return False
    actual = {key: document.get(key) for key in ("id", "content", "structData")}
    return canonical_lcs_document(actual) == canonical_lcs_document(row)


def public(job):
    if not job:
        return None
    result = {key: job[key] for key in ("id", "runId", "request", "stage", "operation", "diagnostic",
                                        "failureReason", "lastCompletedStep", "restoreObservation") if key in job}
    result["revision"] = job.get("revision", 0)
    result["ownership"] = {}
    result["filenames"] = {}
    # Old Monitor jobs were registered without an ownership check. Keep their
    # state visible for cancellation/recovery even if the stored envelope is bad.
    for which in ("old", "new"):
        try:
            uri = job[which]["row"]["content"]["uri"]
            result["filenames"][which] = uri.rsplit("/", 1)[-1]
        except (KeyError, TypeError, AttributeError):
            pass
        try:
            status = ownership_status(job[which]["row"])
        except (KeyError, TypeError, AttributeError, VersionConflict):
            status = "unverified"
        if which == "new" and status in {"legacy_registry", "legacy_missing"}:
            status = "unverified"
        result["ownership"][which] = status
    try:
        url = job["new"]["row"]["structData"]["url"]
        link = urlsplit(url)
        if link.scheme == "https" and link.netloc.lower() == SHAREPOINT_HOST:
            result["sourceUrl"] = url
    except (KeyError, TypeError, AttributeError, ValueError):
        pass
    return result


def plan_inputs(job):
    return {key: job[key] for key in ("request", "old", "new")}


class VersionService:
    def __init__(self, journal, gateway=VertexLibrary, *, restore_visibility_window=timedelta(minutes=15)):
        self.journal = journal
        self.gateway = gateway
        self.restore_visibility_window = restore_visibility_window

    def preview(self, req):
        cloud = self.gateway(LIBRARIES[req.library])
        old = cloud.manifest(req.old_manifest, req.old_id, allow_legacy=True)
        new = cloud.manifest(req.new_manifest, req.new_id)
        if old["row"]["content"]["uri"] == new["row"]["content"]["uri"]:
            raise VersionConflict("旧版の原文は復旧用に別パスで保持してください")
        if not matches(cloud.document(req.old_id), old["row"]):
            raise VersionConflict("旧版は現行索引と一致しません。回復 manifest を確認してください")
        if cloud.document(req.new_id) is not None:
            raise VersionConflict("新版 ID は既に存在します")
        inputs = {"request": req.model_dump(), "old": old, "new": new}
        return {**inputs, "id": digest(inputs), "stage": "prepared"}

    def register(self, req, expected, actor, *, command_id=None, token=None, allow_new=True):
        request = req.model_dump()
        if command_id:
            current = self.journal.registration(request, expected, actor, command_id=command_id,
                                                token=token, allow_new=allow_new)
            if current is not None:
                return public(current)
        else:
            current = self.journal.current(req.library)
            if current and current["stage"] not in FREE_SLOT and current["id"] == expected and current["request"] == request:
                return public(current)
        job = self.preview(req)
        if job["id"] != expected:
            raise VersionConflict("事前確認の後に入力が変更されました")
        job.update(runId=uuid4().hex, revision=0, createdAt=datetime.now(timezone.utc))
        if command_id:
            return public(self.journal.registration(request, expected, actor, command_id=command_id,
                                                    token=token, allow_new=allow_new, candidate=job))
        return public(self.journal.create(job, actor))

    def advance(self, library, job_id, run_id, actor, action, expected_stage, revision=None, *, origin_revision=None):
        if type(revision) is not int or revision < 0:
            raise VersionConflict("保存済みの段階番号を再読込してから操作してください")
        if origin_revision is None:
            origin_revision = revision
        if type(origin_revision) is not int or not 0 <= origin_revision <= revision:
            raise VersionConflict("元の操作の段階番号を再確認してください")
        if library not in LIBRARIES or action not in {"next", "restore", "cancel", "park", "recall"}:
            raise VersionConflict("対象外のライブラリまたは未対応の操作です")
        if action in {"park", "recall"}:
            return public(self.journal.move_recovery(library, job_id, run_id, actor, action, expected_stage, revision))
        if expected_stage == "parked":
            raise VersionConflict("保留中の換版を再開してください")

        def apply(job, renew):
            before = job["stage"]
            if job["request"]["library"] != library or digest(plan_inputs(job)) != job_id:
                raise VersionConflict("登録した換版計画と一致しません")
            if before != expected_stage or revision != job.get("revision", 0):
                return
            job.pop("diagnostic", None)
            job.pop("failureReason", None)
            try:
                self._step(job, action, renew)
            except Exception as exc:
                job["diagnostic"] = exception_diagnostic(exc)
                if isinstance(exc, VersionConflict):
                    # Domain checks use operator-safe messages. Provider responses
                    # can contain file contents and must stay out of this receipt.
                    job["failureReason"] = str(exc)
                raise
            if job["stage"] != before:
                job["revision"] = job.get("revision", 0) + 1
                if not job.get("diagnostic"):
                    job["lastCompletedStep"] = job["stage"]
        return public(self.journal.advance(library, job_id, run_id, actor, apply, origin_revision))

    @staticmethod
    def _backup(cloud, job, which, renew):
        stored = job[which]
        uri = stored["row"]["content"]["uri"]
        bucket = LIBRARIES[job["request"]["library"]].bucket
        name = "original" if which == "old" else "replacement"
        target = f"gs://{bucket}/monitor_recovery/{job['id']}/{name}"
        renew()
        generation = cloud.keep_copy(uri, stored["original"], target)
        job["recoveryUri" if which == "old" else "newRecoveryUri"] = target
        job["archiveGeneration" if which == "old" else "newArchiveGeneration"] = generation

    @staticmethod
    def _import_source(cloud, job, which, renew):
        stored = job[which]
        uri = stored["row"]["content"]["uri"]
        backup = job.get("recoveryUri" if which == "old" else "newRecoveryUri")
        generation = job.get("archiveGeneration" if which == "old" else "newArchiveGeneration")
        if backup and generation:
            if cloud.asset(backup) != generation:
                raise VersionConflict("保管した原文の世代が一致しません")
            # Recreate a missing original at the manifest URI, never overwrite other bytes.
            renew()
            return cloud.keep_copy(backup, generation, uri)
        if cloud.asset(uri) != stored["original"]:
            raise VersionConflict("登録した原文と一致しません。検証済みの原文を確認してください")
        return stored["original"]

    @staticmethod
    def _idle(cloud):
        if cloud.imports_pending():
            raise VersionPending("この庫では処理が進行中です。完了後に再確認してください")

    def _prepare_delete(self, cloud, job, renew):
        req = Replacement.model_validate(job["request"])
        old = job["old"]["row"]
        existing = cloud.document(old["id"])
        if existing is None:
            if job["stage"] == "deleting" and job.get("archiveGeneration"):
                # A successful delete can precede loss of the HTTP or Firestore acknowledgement.
                job["stage"] = "deleted"
                return
            raise VersionConflict("旧版が既に削除されています")
        if not matches(existing, old) or cloud.document(req.new_id) is not None:
            raise VersionConflict("削除対象の旧版、または新版 ID の状態が事前確認から変わりました")
        for which in ("old", "new"):
            stored = cloud.manifest(getattr(req, which + "_manifest"), getattr(req, which + "_id"),
                                    allow_legacy=(which == "old"))
            if stored != job[which]:
                raise VersionConflict("登録後に manifest または原文が変更されました")
        self._idle(cloud)
        if job["stage"] == "prepared" or not job.get("newArchiveGeneration"):
            for which in ("old", "new"):
                self._backup(cloud, job, which, renew)
            # The copies and the validated manifest snapshots must be durable BEFORE DELETE.
            job["validatedPlan"] = job["id"]
            job["stage"] = "deleting"
            return
        for uri, generation in ((job["recoveryUri"], job["archiveGeneration"]),
                                (job["newRecoveryUri"], job["newArchiveGeneration"])):
            if cloud.asset(uri) != generation:
                raise VersionConflict("復旧用原文の確認が必要です")
        job["readerBeforeDelete"] = cloud.verify_reader()
        # Re-read both IDs after potentially slow metadata and reader checks.
        if not matches(cloud.document(old["id"]), old) or cloud.document(req.new_id) is not None:
            raise VersionConflict("削除直前に文書が変更されました。対象 ID を確認してください")
        renew()
        cloud.delete(old["id"])
        job["stage"] = "deleted"

    def _import(self, cloud, job, which, renew):
        self._idle(cloud)
        old, new = job["old"]["row"], job["new"]["row"]
        if which == "new" and cloud.document(old["id"]) is not None:
            raise VersionConflict("旧版の削除完了を確認できません")
        row = job[which]["row"]
        # Covers jobs imported from earlier Monitor versions without a reader receipt.
        if job.get("validatedPlan") != job["id"]:
            LIBRARIES[job["request"]["library"]].validate_document(row, row["id"], allow_legacy=(which == "old"))
        job[which + "ImportSource"] = self._import_source(cloud, job, which, renew)
        existing = cloud.document(row["id"])
        if existing is not None:
            if not matches(existing, row):
                raise VersionConflict("既存の文書 ID が別の内容を指しています")
            # A timeout may have hidden a successful submit; indexing can take
            # longer than the LRO. Resubmit only after a confirmed failure.
            index_error = (existing.get("indexStatus") or {}).get("errorSamples")
            indexing = (existing.get("indexStatus") or {}).get("pendingMessage")
            if job.get("failedImport") != which or (not index_error and not indexing and cloud.searchable(row)):
                job["stage"] = "verify_" + which
                if which == "old":
                    job.pop("restoreObservation", None)
                return
        renew()
        job["operation"] = cloud.submit(row)
        if which == "old":
            job.pop("restoreObservation", None)
        job.pop("failedImport", None)
        job["stage"] = "importing" if which == "new" else "restoring"

    def _ready(self, cloud, job, which):
        row = job[which]["row"]
        # Search can span several pages. Check the object and exact GET again
        # after that search, before relying on the result for cleanup.
        visible = cloud.searchable(row)
        expected = job.get(which + "ImportSource")
        if expected is None:
            expected = (job.get("recoveredSource") if which == "old" else None) or job[which]["original"]
        if which == "old":
            source = cloud.existing_asset(row["content"]["uri"])
            if source != expected:
                # The same recovery plan can reinstate a missing original; a
                # differently occupied path is never overwritten.
                job["stage"] = "restore_failed"
                job["diagnostic"] = {"category": "source_missing" if source is None else "material"}
                return False
        elif cloud.asset(row["content"]["uri"]) != expected:
            raise VersionConflict("索引照合時の原文世代がインポート時と一致しません")
        indexed = cloud.document(row["id"])
        if indexed is None:
            if which == "old" and job["stage"] in {"remove_new", "await_old_citation"}:
                job["stage"] = "restore_failed"
                job["diagnostic"] = {"category": "index_timeout"}
                return False
            return self._wait_for_index(job, which)
        if not matches(indexed, row):
            raise VersionConflict("索引の文書と登録した manifest が一致しません")
        status = indexed.get("indexStatus") or {}
        if status.get("errorSamples"):
            job["failedImport"] = which
            job["diagnostic"] = rpc_diagnostic(status["errorSamples"], 1)
            job["stage"] = "import_failed" if which == "new" else "restore_failed"
            return False
        if visible and not status.get("pendingMessage"):
            return True
        return self._wait_for_index(job, which)

    def _wait_for_index(self, job, which):
        job["diagnostic"] = {"category": "waiting"}
        if which == "old":
            # This window belongs to the run, not a worker process or a browser.
            now = datetime.now(timezone.utc)
            observation = job.setdefault("restoreObservation", {"startedAt": now, "checks": 0})
            observation.update(checkedAt=now, checks=observation["checks"] + 1)
            if now - observation["startedAt"] >= self.restore_visibility_window:
                job["diagnostic"] = {"category": "index_timeout"}
                job["stage"] = "restore_failed"
                job["failedImport"] = "old"
        return False

    def _verify(self, cloud, job, which):
        if which == "old":
            if self._ready(cloud, job, which):
                job["stage"] = "remove_new"
            return
        old = job["old"]["row"]
        self._idle(cloud)
        if cloud.document(old["id"]) is None and not cloud.searchable(old) and self._ready(cloud, job, "new"):
            job["stage"] = "completed"

    def _step(self, job, action, renew):
        stage = job["stage"]
        if stage in COMPLETE:
            return
        if action == "cancel":
            if stage != "prepared":
                raise VersionConflict("削除開始後は復旧操作を使用してください")
            job["stage"] = "cancelled"
            return
        cloud = self.gateway(LIBRARIES[job["request"]["library"]])
        old, new = job["old"]["row"], job["new"]["row"]
        if action == "restore":
            if stage == "deleting" and matches(cloud.document(old["id"]), old):
                job["stage"] = "cancelled"
                return
            if stage not in {"deleting", "deleted", "import_failed", "verify_new", "await_citation"}:
                raise VersionConflict("進行中の処理が確定してから復旧してください")
            self._idle(cloud)
            job["stage"] = "restore_start"
        elif stage in {"prepared", "deleting"}:
            self._prepare_delete(cloud, job, renew)
        elif stage in {"deleted", "import_failed", "restore_start", "restore_failed"}:
            self._import(cloud, job, "old" if stage in {"restore_start", "restore_failed"} else "new", renew)
        elif stage in {"importing", "restoring"}:
            result, diagnostic = cloud.operation(job["operation"])
            if result == "done":
                job["stage"] = "verify_new" if stage == "importing" else "verify_old"
            elif result in {"failed", "missing"}:
                job["diagnostic"] = diagnostic
                if result == "failed":
                    job["failedImport"] = "new" if stage == "importing" else "old"
                job["stage"] = "import_failed" if stage == "importing" else "restore_failed"
        elif stage in {"verify_new", "await_citation", "verify_old"}:
            self._verify(cloud, job, "old" if stage == "verify_old" else "new")
        elif stage in {"remove_new", "await_old_citation"}:
            self._idle(cloud)
            existing = cloud.document(new["id"])
            if existing is not None:
                if not matches(existing, new):
                    raise VersionConflict("別の文書を削除できません")
                if not self._ready(cloud, job, "old"):
                    return
                # The target might have changed during the old version's search.
                latest = cloud.document(new["id"])
                if latest is not None:
                    if not matches(latest, new):
                        raise VersionConflict("削除直前に新版の内容が変更されました")
                    renew()
                    cloud.delete(new["id"])
            # A previous read or the delete acknowledgment is insufficient proof
            # of the final pair. Keep the run open if either index changed.
            if cloud.document(new["id"]) is None and not cloud.searchable(new) and self._ready(cloud, job, "old"):
                job["stage"] = "restored"
        else:
            raise VersionConflict("処理状態を確認できません")
