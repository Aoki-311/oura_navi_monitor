from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from google.api_core.exceptions import FailedPrecondition, NotFound
from google.cloud import firestore
from google.cloud.firestore_v1.base_query import FieldFilter

import requests
from google.auth.exceptions import GoogleAuthError

from app.repositories.export_files import ExportFiles, ExportStorageUnavailable
from app.settings import Settings

logger = logging.getLogger(__name__)


class ExportJobRepository:
    def __init__(self, settings: Settings, *, client: Any | None = None, files: ExportFiles | None = None) -> None:
        database = str(settings.monitor_firestore_database or "(default)").strip() or "(default)"
        self._client = client or firestore.Client(project=settings.monitor_project_id, database=database)
        self._collection = settings.monitor_firestore_export_collection
        self.files = files or ExportFiles(settings.monitor_export_bucket)

    def put_idempotent(self, job: dict[str, Any]) -> dict[str, Any]:
        """Create one export per deterministic job id, replacing only an expired job."""

        job_id = str(job.get("job_id") or "").strip()
        if not job_id:
            raise ValueError("job_id is required")
        reference = self._client.collection(self._collection).document(job_id)

        metadata = dict(job)
        content = metadata.pop("content", None)
        if content is not None:
            metadata["file"] = self.files.write(job_id, content.encode("utf-8"))

        @firestore.transactional
        def commit(transaction: Any) -> tuple[dict, dict | None]:
            snapshot = reference.get(transaction=transaction)
            current = dict(snapshot.to_dict() or {}) if snapshot.exists else None
            if current is not None and not self.is_expired(current):
                return current, None
            transaction.set(reference, metadata)
            return metadata, current

        # A commit timeout may have persisted the pointer. Never remove that upload on
        # an ambiguous outcome. The bucket lifecycle bounds unreferenced file retention.
        winner, replaced = commit(self._client.transaction())
        if replaced is not None:
            self._discard_file(replaced)
        if metadata.get("file") != winner.get("file"):
            self._discard_file(metadata)
        return winner

    def get(self, job_id: str) -> dict[str, Any] | None:
        document = self._client.collection(self._collection).document(str(job_id)).get()
        return dict(document.to_dict() or {}) if document.exists else None

    def delete(self, job_id: str, *, expected: dict | None = None) -> None:
        reference = self._client.collection(self._collection).document(str(job_id))
        snapshot = reference.get()
        if snapshot.exists:
            current = snapshot.to_dict() or {}
            if expected is not None and any(current.get(k) != expected.get(k) for k in ("file", "created_at", "request_hash")):
                return
            self._delete_snapshot(snapshot)

    def _discard_file(self, job: dict) -> None:
        if job.get("file"):
            try:
                self.files.delete(job["file"])
            except (requests.RequestException, GoogleAuthError, ExportStorageUnavailable):
                # The row is inaccessible and the private bucket lifecycle retries cleanup.
                logger.warning("Deferred cleanup of an expired or unused Monitor export")

    def _delete_snapshot(self, document) -> bool:
        job = document.to_dict() or {}
        try:
            document.reference.delete(option=self._client.write_option(last_update_time=document.update_time))
        except (FailedPrecondition, NotFound):
            return False
        self._discard_file(job)
        return True

    def cleanup_expired(self, *, limit: int = 200) -> int:
        query = (
            self._client.collection(self._collection)
            .where(filter=FieldFilter("expires_at", "<", datetime.now(timezone.utc)))
            .limit(max(1, min(int(limit), 500)))
        )
        removed = 0
        for document in query.stream():
            # Another request can replace this expired idempotent job after the scan.
            if self._delete_snapshot(document):
                removed += 1
        return removed

    @staticmethod
    def is_expired(job: dict[str, Any]) -> bool:
        value = job.get("expires_at")
        if not isinstance(value, datetime):
            return True
        timestamp = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return timestamp < datetime.now(timezone.utc)
