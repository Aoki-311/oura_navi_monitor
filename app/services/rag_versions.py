from datetime import datetime, timezone
from uuid import uuid4

from app.domain.rag_versions import LIBRARIES, Replacement, VersionConflict, VersionPending, digest, ownership_status
from app.repositories.rag_versions import COMPLETE, VertexLibrary


def matches(document, row):
    return bool(document and all(document.get(key) == row[key] for key in ("id", "content", "structData")))


def public(job):
    if not job:
        return None
    result = {key: job[key] for key in ("id", "runId", "request", "stage", "operation") if key in job}
    result["revision"] = job.get("revision", 0)
    result["ownership"] = {}
    # Old Monitor jobs were registered without an ownership check. Keep their
    # state visible for cancellation/recovery even if the stored envelope is bad.
    for which in ("old", "new"):
        try:
            status = ownership_status(job[which]["row"])
        except (KeyError, TypeError, AttributeError, VersionConflict):
            status = "unverified"
        if which == "new" and status in {"legacy_registry", "legacy_missing"}:
            status = "unverified"
        result["ownership"][which] = status
    return result


def plan_inputs(job):
    return {key: job[key] for key in ("request", "old", "new")}


class VersionService:
    def __init__(self, journal, gateway=VertexLibrary):
        self.journal = journal
        self.gateway = gateway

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
            if current and current["stage"] not in COMPLETE and current["id"] == expected and current["request"] == request:
                return public(current)
        job = self.preview(req)
        if job["id"] != expected:
            raise VersionConflict("事前確認の後に入力が変更されました")
        job.update(runId=uuid4().hex, revision=0, createdAt=datetime.now(timezone.utc))
        if command_id:
            return public(self.journal.registration(request, expected, actor, command_id=command_id,
                                                    token=token, allow_new=allow_new, candidate=job))
        return public(self.journal.create(job, actor))

    def advance(self, library, job_id, run_id, actor, action, expected_stage, revision=None):
        if type(revision) is not int or revision < 0:
            raise VersionConflict("保存済みの段階番号を再読込してから操作してください")
        if library not in LIBRARIES or action not in {"next", "restore", "cancel"}:
            raise VersionConflict("対象外のライブラリまたは未対応の操作です")

        def apply(job, renew):
            before = job["stage"]
            if job["request"]["library"] != library or digest(plan_inputs(job)) != job_id:
                raise VersionConflict("登録した換版計画と一致しません")
            if before != expected_stage or revision != job.get("revision", 0):
                return
            self._step(job, action, renew)
            if job["stage"] != before:
                job["revision"] = job.get("revision", 0) + 1
        return public(self.journal.advance(library, job_id, run_id, actor, apply))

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
            if job.get("failedImport") != which or (not index_error and cloud.searchable(row)):
                job["stage"] = "verify_" + which
                return
        renew()
        job["operation"] = cloud.submit(row)
        job.pop("failedImport", None)
        job["stage"] = "importing" if which == "new" else "restoring"

    @staticmethod
    def _ready(cloud, job, which):
        row = job[which]["row"]
        # Search can span several pages. Check the object and exact GET again
        # after that search, before relying on the result for cleanup.
        visible = cloud.searchable(row)
        expected = job.get(which + "ImportSource")
        if expected is None:
            expected = (job.get("recoveredSource") if which == "old" else None) or job[which]["original"]
        if which == "old" and job["stage"] in {"remove_new", "await_old_citation"}:
            if cloud.existing_asset(row["content"]["uri"]) != expected:
                # The same recovery plan can reinstate a missing original; a
                # differently occupied path is never overwritten.
                job["stage"] = "restore_failed"
                return False
        elif cloud.asset(row["content"]["uri"]) != expected:
            raise VersionConflict("索引照合時の原文世代がインポート時と一致しません")
        indexed = cloud.document(row["id"])
        if indexed is None:
            if which == "old" and job["stage"] in {"remove_new", "await_old_citation"}:
                job["stage"] = "restore_failed"
            return False
        if not matches(indexed, row):
            raise VersionConflict("索引の文書と登録した manifest が一致しません")
        status = indexed.get("indexStatus") or {}
        if status.get("errorSamples"):
            job["failedImport"] = which
            job["stage"] = "import_failed" if which == "new" else "restore_failed"
            return False
        return visible and not status.get("pendingMessage")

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
            result = cloud.operation(job["operation"])
            if result == "done":
                job["stage"] = "verify_new" if stage == "importing" else "verify_old"
            elif result in {"failed", "missing"}:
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
