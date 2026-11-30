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

    def _retry_target(self, reference, transaction=None) -> dict | None:
        claim = reference.get(transaction=transaction).to_dict() or {}
        public_id = claim.get("active_export_id")
        if not public_id:
            # Older releases stored the file receipt directly under the retry key.
            return claim or None
        receipt = self._client.collection(self._collection).document(public_id).get(transaction=transaction)
        return receipt.to_dict() if receipt.exists else None

    def get_for_retry(self, retry_id: str) -> dict | None:
        return self._retry_target(self._client.collection(self._collection).document(retry_id))

    def put_idempotent(self, job: dict[str, Any], *, retry_id: str) -> dict[str, Any]:
        """Publish a unique download receipt and its retry-key pointer atomically."""

        job_id = str(job.get("job_id") or "").strip()
        if not job_id or not retry_id or retry_id == job_id:
            raise ValueError("A download receipt and its retry key require distinct IDs")
        collection = self._client.collection(self._collection)
        reference = collection.document(job_id)
        claim_ref = collection.document(retry_id)

        metadata = dict(job)
        content = metadata.pop("content", None)
        if content is not None:
            metadata["file"] = self.files.write(job_id, content.encode("utf-8"))

        @firestore.transactional
        def commit(transaction: Any) -> tuple[dict, dict | None]:
            current = self._retry_target(claim_ref, transaction=transaction)
            if current is not None and not self.is_expired(current):
                return current, None
            transaction.create(reference, metadata)
            transaction.set(claim_ref, {"active_export_id": job_id, "expires_at": metadata["expires_at"]})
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
            .where(filter=FieldFilter("expires_at", "<", self.now()))
            .limit(max(1, min(int(limit), 500)))
        )
        removed = 0
        for document in query.stream():
            # Another request can replace this expired idempotent job after the scan.
            if self._delete_snapshot(document):
                removed += 1
        return removed

    @staticmethod
    def now() -> datetime:
        return datetime.now(timezone.utc)

    @classmethod
    def is_expired(cls, job: dict[str, Any]) -> bool:
        value = job.get("expires_at")
        if not isinstance(value, datetime):
            return True
        timestamp = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return timestamp <= cls.now()
