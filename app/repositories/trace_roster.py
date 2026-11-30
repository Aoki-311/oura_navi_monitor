"""Live, collection-validated roster lookup for conversation and message pages."""
from __future__ import annotations

import logging
from queue import Empty, Queue
from threading import Lock

from google.api_core.exceptions import GoogleAPICallError, ServiceUnavailable
from google.cloud.firestore_v1 import _helpers
from google.cloud.firestore_v1.types import ListenRequest, StructuredQuery, Target

from app.domain.analysis_scopes import AnalysisScope
from app.domain.roster_records import read_canonical_roster_collection
from app.domain.user_identity import attach_person_numbers, legacy_person_number

logger = logging.getLogger(__name__)


def trace_lookup(rows, directory):
    records = read_canonical_roster_collection(row for row in rows if row.get("is_deleted") is not True)
    active = [r.value for r in records if r.identity_eligible and r.evaluation.membership.includes(AnalysisScope.USER_MAP)]
    attach_person_numbers(active, directory)
    result = {("inactive_management", r.value["roster_id"]): r.value for r in records
              if r.identity_eligible and r.value["is_active"] is False}
    for row in active:
        for alias in {row["analytics_number"], legacy_person_number(row)}:
            key = ("analysis", alias)
            result[key] = None if key in result else row
    return result


class LiveTraceRoster:
    """A request returns only after Firestore confirms all targets on its stream are current.

    The collection target supplies changes even from older writers. Each request adds
    one point-read target. Its CURRENT followed by a stream-wide read time is the
    fence: cached rows alone never authorize a request. Reconnects start cold.
    """
    COLLECTION = 1

    def __init__(self, directory, client, collection, timeout):
        self.directory = directory
        self.client = client
        self.collection = collection
        self.timeout = timeout
        self.lock = Lock()
        self.stream = None
        self.requests = None
        self.base = f"{client._database_string}/documents"
        self.rows = {}
        self.users = {}
        self.target_id = self.COLLECTION
        self.current = False
        self.changed = True

    def _send(self, **target):
        self.requests.put(ListenRequest(database=self.client._database_string, **target))

    def _open(self):
        self.requests = queue = Queue()

        def outgoing():
            try:
                for request in iter(lambda: queue.get(timeout=self.timeout), None):
                    yield request
            except Empty:
                return

        self.rows = {}
        self.current = False
        self.changed = True
        query = StructuredQuery(from_=[StructuredQuery.CollectionSelector(collection_id=self.collection)])
        self._send(add_target=Target(target_id=self.COLLECTION,
                                     query=Target.QueryTarget(parent=self.base, structured_query=query)))
        self.stream = self.client._firestore_api.listen(requests=outgoing(), timeout=self.timeout,
                                                        metadata=self.client._rpc_metadata)

    def _close(self):
        if self.requests is not None:
            self.requests.put(None)
        if self.stream is not None:
            self.stream.cancel()
        self.stream = None
        self.requests = None

    def _synchronize(self, document_id):
        if self.stream is None or not self.stream.is_active():
            self._close()
            self._open()
        self.target_id += 1
        target = self.target_id
        self._send(add_target=Target(target_id=target, documents=Target.DocumentsTarget(
            documents=[f"{self.base}/{self.collection}/{document_id}"])))
        point_current = False
        for response in self.stream:
            kind = response._pb.WhichOneof("response_type")
            change = getattr(response, kind)
            if kind == "target_change":
                state = change.target_change_type.name
                ids = change.target_ids
                if state == "REMOVE" and (target in ids or self.COLLECTION in ids or not ids):
                    raise ServiceUnavailable("Roster watch target removed")
                if state == "RESET":
                    if self.COLLECTION in ids or not ids:
                        self.rows.clear()
                        self.current = False
                        self.changed = True
                    if target in ids or not ids:
                        point_current = False
                if state == "CURRENT":
                    self.current |= self.COLLECTION in ids or not ids
                    point_current |= target in ids or not ids
                if state in ("CURRENT", "NO_CHANGE") and not ids and change.read_time and self.current and point_current:
                    self._send(remove_target=target)
                    return
            elif kind == "document_change" and self.COLLECTION in change.target_ids:
                doc = change.document
                key = doc.name.rsplit("/", 1)[-1]
                self.rows[key] = {**_helpers.decode_dict(doc.fields, self.client), "_document_id": key}
                self.changed = True
            elif kind in ("document_delete", "document_remove", "document_change") and self.COLLECTION in change.removed_target_ids:
                name = change.document.name if kind == "document_change" else change.document
                self.rows.pop(name.rsplit("/", 1)[-1], None)
                self.changed = True
            elif kind == "filter" and change.target_id == self.COLLECTION and change.count != len(self.rows):
                raise ServiceUnavailable("Roster watch count mismatch")
        raise ServiceUnavailable("Roster watch ended before synchronization")

    def get(self, key, view):
        with self.lock:
            prior = self.users.get((view, key))
            try:
                self._synchronize(prior["roster_id"] if prior else "monitor-trace-lookup")
            except GoogleAPICallError as exc:
                self._close()
                logger.warning("Roster watch requires a fresh roster read (%s)", type(exc).__name__)
                fresh = trace_lookup(self.directory.list_users(include_inactive=True), self.directory)
                return fresh.get((view, key))
            if self.changed:
                self.users = trace_lookup(self.rows.values(), self.directory)
                self.changed = False
            return self.users.get((view, key))
