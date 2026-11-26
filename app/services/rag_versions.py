from datetime import datetime, timezone
from uuid import uuid4

from app.domain.rag_versions import LIBRARIES, VersionConflict, digest
from app.repositories.rag_versions import VertexLibrary


def matches(document, row):
    return bool(document and all(document.get(key) == row[key] for key in ("id", "content", "structData")))


def public(job):
    if not job:
        return None
    return {key: job[key] for key in ("id", "runId", "request", "stage", "operation") if key in job}


class VersionService:
    def __init__(self, journal, gateway=VertexLibrary):
        self.journal = journal
        self.gateway = gateway

    def preview(self, req):
        cloud = self.gateway(LIBRARIES[req.library])
        old = cloud.manifest(req.old_manifest, req.old_id)
        new = cloud.manifest(req.new_manifest, req.new_id)
        if old["row"]["content"]["uri"] == new["row"]["content"]["uri"]:
            raise VersionConflict("旧版の原文は復旧用に別パスで保持してください")
        if not matches(cloud.document(req.old_id), old["row"]):
            raise VersionConflict("旧版は現行索引と一致しません。回復 manifest を確認してください")
        if cloud.document(req.new_id) is not None:
            raise VersionConflict("新版 ID は既に存在します")
        inputs = {"request": req.model_dump(), "old": old, "new": new}
        return {**inputs, "id": digest(inputs), "stage": "prepared"}

    def register(self, req, expected, actor):
        job = self.preview(req)
        if job["id"] != expected:
            raise VersionConflict("事前確認の後に入力が変更されました")
        job.update(runId=uuid4().hex, createdAt=datetime.now(timezone.utc))
        return public(self.journal.create(job, actor))

    def _release(self, job, key):
        evidence = self.journal.approval(job["id"])
        until = evidence.get("validUntil")
        if not (evidence.get("service") == "lcs-rag-app"
                and evidence.get("library") == job["request"]["library"]
                and evidence.get("planDigest") == job["id"]
                and evidence.get("revision") and isinstance(until, datetime)
                and until.tzinfo and until > datetime.now(timezone.utc)
                and evidence.get("readerCompatible") is True):
            raise VersionConflict("本番問答サービスの対象版・資料目録の照合待ちです")
        if key:
            proof = evidence.get(key) or {}
            version = job["old" if key == "oldCitation" else "new"]["row"]
            if (proof.get("runId") != job["runId"] or proof.get("documentId") != version["id"] or proof.get("url") != version["structData"]["url"]
                    or not proof.get("requestId") or proof.get("revision") != evidence["revision"]):
                raise VersionConflict("本番回答の文書 ID・引用 URL・リクエスト番号の確認待ちです")

    def advance(self, library, job_id, run_id, actor, action, expected_stage):
        def apply(job):
            if job["stage"] != expected_stage:
                return  # A duplicate of an already acknowledged action.
            self._step(job, action)
        return public(self.journal.advance(library, job_id, run_id, actor, apply))

    def _step(self, job, action):
        stage = job["stage"]
        if stage in {"completed", "restored", "cancelled"}:
            return
        if action == "cancel":
            if stage != "prepared":
                raise VersionConflict("削除開始後は復旧操作を使用してください")
            job["stage"] = "cancelled"
            return
        cloud = self.gateway(LIBRARIES[job["request"]["library"]])
        if action == "restore":
            if stage == "deleting":
                old = job["old"]["row"]
                if matches(cloud.document(old["id"]), old):
                    job["stage"] = "cancelled"
                    return
            if stage not in {"deleting", "deleted", "import_failed", "verify_new", "await_citation"}:
                raise VersionConflict("進行中の処理が確定してから復旧してください")
            if cloud.imports_pending():
                raise VersionConflict("ライブラリの処理が確定してから復旧してください")
            job["stage"] = "restore_start"
            return
        old, new = job["old"]["row"], job["new"]["row"]
        if stage == "restore_start":
            job["recoveredSource"] = cloud.keep_copy(
                job["recoveryUri"], job["archiveGeneration"], old["content"]["uri"])
        if stage not in {"importing", "restoring", "import_failed"}:
            restoring = stage in {"restore_start", "verify_old", "remove_new", "await_old_citation"}
            for key in ("old",) if restoring else ("old", "new"):
                stored = job[key]
                expected = job.get("recoveredSource", stored["original"]) if key == "old" else stored["original"]
                if cloud.asset(stored["row"]["content"]["uri"]) != expected:
                    raise VersionConflict("検証時の原文世代が変更されました")

        if stage in {"prepared", "deleting"}:
            self._release(job, None)
            existing = cloud.document(old["id"])
            if cloud.document(new["id"]) is not None:
                raise VersionConflict("新版 ID が既に存在します")
            if existing is not None and not matches(existing, old):
                raise VersionConflict("削除対象が旧版 manifest と一致しません")
            if stage == "prepared":
                if existing is None:
                    raise VersionConflict("旧版が既に削除されています")
                bucket = LIBRARIES[job["request"]["library"]].bucket
                backup = f"gs://{bucket}/monitor_recovery/{job['id']}/original"
                job["archiveGeneration"] = cloud.keep_copy(old["content"]["uri"], job["old"]["original"], backup)
                job["recoveryUri"] = backup
                # Persist intent before the request that can remove the document.
                job["stage"] = "deleting"
            else:
                if cloud.asset(job["recoveryUri"]) != job["archiveGeneration"]:
                    raise VersionConflict("復旧用原文の確認が必要です")
                if existing is not None:
                    cloud.delete(old["id"])
                job["stage"] = "deleted"
        elif stage in {"deleted", "restore_start"}:
            row = new if stage == "deleted" else old
            if stage == "deleted":
                self._release(job, None)
                if cloud.document(old["id"]) is not None:
                    raise VersionConflict("旧版の削除完了を確認できません")
            existing = cloud.document(row["id"])
            if existing is not None and not matches(existing, row):
                raise VersionConflict("既存の文書 ID が別の内容を指しています")
            job["operation"] = cloud.submit(row)
            job["stage"] = "importing" if stage == "deleted" else "restoring"
        elif stage in {"importing", "restoring"}:
            result = cloud.operation(job["operation"])
            if result == "done":
                job["stage"] = "verify_new" if stage == "importing" else "verify_old"
            elif result == "failed":
                job["stage"] = "import_failed" if stage == "importing" else "restore_start"
        elif stage in {"verify_new", "verify_old"}:
            row = new if stage == "verify_new" else old
            if matches(cloud.document(row["id"]), row) and cloud.searchable(row):
                job["stage"] = "await_citation" if stage == "verify_new" else "remove_new"
        elif stage == "remove_new":
            if cloud.imports_pending():
                raise VersionConflict("ライブラリの処理完了待ちです")
            if not matches(cloud.document(old["id"]), old) or not cloud.searchable(old):
                raise VersionConflict("旧版の復旧確認待ちです")
            existing = cloud.document(new["id"])
            if existing:
                if not matches(existing, new):
                    raise VersionConflict("別の文書を削除できません")
                cloud.delete(new["id"])
            job["stage"] = "await_old_citation"
        elif stage in {"await_citation", "await_old_citation"}:
            restored = stage == "await_old_citation"
            row, removed = (old, new) if restored else (new, old)
            self._release(job, "oldCitation" if restored else "newCitation")
            if (cloud.document(removed["id"]) is not None or cloud.searchable(removed)
                    or not matches(cloud.document(row["id"]), row) or not cloud.searchable(row)):
                raise VersionConflict("索引の最終照合待ちです")
            job["stage"] = "restored" if restored else "completed"
        elif stage == "import_failed":
            raise VersionConflict("インポートが失敗しました。復旧を選択してください")
        else:
            raise VersionConflict("処理状態を確認できません")
