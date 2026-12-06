"""Serialize hosted web material writes with Monitor's service-promotion lock."""
from contextlib import ExitStack, contextmanager
from functools import lru_cache
import logging
import os
import re
from uuid import UUID, uuid4

from fastapi import HTTPException, Request
from google.api_core.exceptions import GoogleAPICallError, RetryError
from google.auth.exceptions import GoogleAuthError
from google.cloud import firestore

from app.material_registration_contract import PARENT, same_resource
from app.release_scope import (
    MATERIAL_INGRESS_COLLECTION, MONITOR_RELEASE_OWNER, service_lock_document_id, validated_tombstone_disposition,
)

PAUSED = "リリース作業のため、資料の変更を一時停止しています。完了後にもう一度お試しください。"
UNAVAILABLE = "資料を変更できる状態か確認できません。しばらくしてからもう一度お試しください。"
FIRESTORE_ERRORS = (GoogleAPICallError, GoogleAuthError, RetryError, ValueError)
STATUS_LOOKUP = "/api/admin/materials/{library}/originals/status"
logger = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def release_database():
    owner = MONITOR_RELEASE_OWNER
    return firestore.Client(project=owner["project"], database=owner["firestoreDatabase"])


def lock_document(db):
    owner = MONITOR_RELEASE_OWNER
    return db.collection(owner["releaseLockCollection"]).document(service_lock_document_id(owner))


def release_in_progress(lock):
    return lock is not None and validated_tombstone_disposition(lock, expected_owner=MONITOR_RELEASE_OWNER) != "aborted_pre"


def hosted_revision():
    service, revision = os.getenv("K_SERVICE"), os.getenv("K_REVISION")
    if not service and not revision:
        return None
    if service != MONITOR_RELEASE_OWNER["service"] or not re.fullmatch(re.escape(service) + r"-[a-z0-9-]+", revision or ""):
        raise ValueError("unexpected hosted Monitor identity")
    return revision


def material_release_reason():
    try:
        if hosted_revision() and release_in_progress(lock_document(release_database()).get(timeout=5).to_dict()):
            return PAUSED
    except FIRESTORE_ERRORS:
        return UNAVAILABLE
    return ""


@contextmanager
def admitted_request(db, revision, request):
    lock = lock_document(db)
    marker = lock.collection(MATERIAL_INGRESS_COLLECTION).document(uuid4().hex)
    transaction = db.transaction()

    @firestore.transactional
    def reserve(tx):
        if release_in_progress(lock.get(transaction=tx, timeout=5).to_dict()):
            raise HTTPException(503, PAUSED)
        tx.create(marker, {"revision": revision, "method": request.method, "route": request.scope["route"].path,
                           "path": request.url.path, "startedAt": firestore.SERVER_TIMESTAMP})

    reserve(transaction)
    # Only remove the generation this request created. On process loss a future
    # promotion reports this marker; elapsed time alone cannot prove a writer stopped.
    version = transaction.write_results[0].update_time
    try:
        yield lock
    finally:
        try:
            marker.delete(option=firestore.LastUpdateOption(version), timeout=5)
        except FIRESTORE_ERRORS:
            logger.exception("Could not release material request %s on revision %s", marker.id, revision)


def material_write_window(request: Request):
    if request.method in {"GET", "HEAD", "OPTIONS"} or (
        request.method == "POST" and request.scope["route"].path == STATUS_LOOKUP
    ):
        yield
        return
    with ExitStack() as leases:
        try:
            revision = hosted_revision()
            if revision:
                request.state.material_release_lock = leases.enter_context(admitted_request(release_database(), revision, request))
        except FIRESTORE_ERRORS as exc:
            raise HTTPException(503, UNAVAILABLE) from exc
        yield


def handoff_document(lock, token):
    return lock.collection(MATERIAL_INGRESS_COLLECTION).document("dispatch-" + str(UUID(str(token))))


def start_handoff(lock, job, revision, lib, batch_id, token, receipt_path):
    # The HTTP reservation is still active when this second marker is created.
    # It covers an accepted (or unacknowledged) :run that isn't listed yet.
    ref = handoff_document(lock, token)
    value = {"kind": "job_handoff", "revision": revision, "job": job, "library": lib.id,
             "batchId": str(batch_id), "dispatchToken": token, "receiptPath": receipt_path,
             "startedAt": firestore.SERVER_TIMESTAMP}
    created = ref.create(value, timeout=5)
    return ref, created.update_time


def release_marker(ref, version):
    try:
        ref.delete(option=firestore.LastUpdateOption(version), timeout=5)
    except FIRESTORE_ERRORS:
        logger.exception("Could not release material handoff %s", ref.id)
        return False
    return True


def acknowledge_handoff(lib, batch, token, owner, *, mutation=False):
    from app.services.material_upload_batches import StoredOwner, paths
    job_name = os.getenv("CLOUD_RUN_JOB")
    if not job_name:
        raise ValueError("missing material Job identity")
    try:
        ref = handoff_document(lock_document(release_database()), token)
        snapshot = ref.get(timeout=5)
        if not snapshot.exists:
            return True
        marker = snapshot.to_dict()
        section = "mutations" if mutation else "registrations"
        receipt = f"gs://{lib.bucket}/{paths(lib, StoredOwner(owner))}/{section}/{batch}.json"
        if (marker.get("kind") != "job_handoff" or marker.get("dispatchToken") != str(token)
                or marker.get("library") != lib.id or marker.get("batchId") != str(batch)
                or marker.get("receiptPath") != receipt or not same_resource(marker.get("job"), f"{PARENT}/jobs/{job_name}")):
            logger.error("Material worker cannot reconcile release handoff %s with its own intake", ref.id)
            return False
        return release_marker(ref, snapshot.update_time)
    except FIRESTORE_ERRORS:
        logger.exception("Could not reconcile material handoff %s", token)
        return False
