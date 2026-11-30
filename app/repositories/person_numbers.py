"""Permanent anonymous analytics aliases in the Monitor unique-claims collection."""
from __future__ import annotations

import hashlib
import re
from threading import Lock

from google.cloud import firestore

from app.domain.user_identity import person_number_candidates


class PersonNumberRegistry:
    def __init__(self, client, collection):
        self._client = client
        self._collection = collection
        self._cache: dict[str, str] = {}
        self._lock = Lock()

    def _owner(self, key):
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return self._collection.document("analytics_owner_" + digest)

    @staticmethod
    def _stored_number(doc, key):
        value = doc.to_dict() or {}
        code = value.get("number")
        if value.get("target_id") != key or not isinstance(code, str) or not re.fullmatch(r"[a-f0-9]{5}", code):
            raise ValueError("invalid analytics number assignment")
        return code

    def prepare(self, tx, key):
        """Read reservations before the caller writes either the roster or audit records."""
        owner = self._owner(key)
        current = owner.get(transaction=tx)
        if current.exists:
            return self._stored_number(current, key), []
        for code in person_number_candidates(key):
            slot = self._collection.document("analytics_number_" + code)
            occupied = slot.get(transaction=tx)
            if occupied.exists:
                continue
            return code, [(owner, {"claim_type": "analytics_owner", "number": code, "target_id": key}),
                          (slot, {"claim_type": "analytics_number", "target_id": key})]
        raise ValueError("analytics number capacity exhausted")

    def ensure(self, keys):
        keys = sorted(set(keys))
        # Only committed assignments enter this process cache. An alias never expires
        # or changes owners, including after an email change or roster archival.
        with self._lock:
            result = {key: self._cache[key] for key in keys if key in self._cache}
            missing = [key for key in keys if key not in result]
            for start in range(0, len(missing), 100):
                batch = missing[start:start + 100]
                refs = [self._owner(key) for key in batch]
                by_id = {ref.id: key for ref, key in zip(refs, batch)}
                for doc in self._client.get_all(refs):
                    if doc.exists:
                        key = by_id[doc.id]
                        result[key] = self._stored_number(doc, key)
                unassigned = [key for key in batch if key not in result]
                if unassigned:
                    result.update(self._reserve_batch(unassigned))
            if len(set(result.values())) != len(result):
                raise ValueError("duplicate analytics number assignment")
            if len(self._cache) + len(missing) > 8192:
                self._cache.clear()
            self._cache.update({key: result[key] for key in missing[:8192]})
        return result

    def _reserve_batch(self, keys):
        @firestore.transactional
        def commit(tx):
            owners = {self._owner(key).id: key for key in keys}
            assigned = {}
            for doc in self._client.get_all([self._owner(key) for key in keys], transaction=tx):
                if doc.exists:
                    key = owners[doc.id]
                    assigned[key] = self._stored_number(doc, key)
            candidates = {key: person_number_candidates(key) for key in keys if key not in assigned}
            planned = {}
            used = set(assigned.values())
            while candidates:
                proposed = {key: next((code for code in stream if code not in used), None)
                            for key, stream in candidates.items()}
                if None in proposed.values():
                    raise ValueError("analytics number capacity exhausted")
                slots = {code: self._collection.document("analytics_number_" + code) for code in proposed.values()}
                for doc in self._client.get_all(slots.values(), transaction=tx):
                    if doc.exists:
                        used.add(doc.id.removeprefix("analytics_number_"))
                for key, code in proposed.items():
                    if code not in used:
                        planned[key] = code
                        used.add(code)
                        del candidates[key]
            for key, code in planned.items():
                tx.set(self._owner(key), {"claim_type": "analytics_owner", "number": code, "target_id": key})
                tx.set(self._collection.document("analytics_number_" + code), {"claim_type": "analytics_number", "target_id": key})
            return {**assigned, **planned}
        return commit(self._client.transaction())
