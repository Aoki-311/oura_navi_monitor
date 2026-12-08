"""Read-only observation of a previously approved, version-pinned search document."""
from collections import OrderedDict
from contextlib import contextmanager
from threading import Lock

from app.domain.material_originals import manifest_fingerprint
from app.domain.rag_versions import SearchObservationPending, VersionConflict
from app.repositories.material_catalog import CLOUD_ERRORS
from app.repositories.material_registration import DocumentParseFailure
from app.services.material_document_proof import SourceVersionChanged, verified_now, verify_source_and_manifests


_search_positions = OrderedDict()
_positions_lock = Lock()


@contextmanager
def observation_cursor(key, saved=None):
    """Keep pagination hints between polls; a hint never substitutes for a search hit."""
    with _positions_lock:
        before = _search_positions.get(key)
        position = dict(saved or {}) if before is None else before.copy()
    try:
        yield position
    finally:
        with _positions_lock:
            # A slower request must not rewind a concurrent observer's newer position.
            if _search_positions.get(key) == before:
                _search_positions[key] = position
                _search_positions.move_to_end(key)
            if len(_search_positions) > 1024:
                _search_positions.popitem(last=False)


def observe_restoration(cloud, lib, frozen, restored, preserved, receipt):
    """Receipt and directory must observe the same original and candidate, including paged search."""
    scope = (lib.id, "restoration", restored["path"], restored["generation"], restored["docId"], frozen["newRow"]["id"])
    try:
        with (observation_cursor((*scope, "new"), receipt.get("newSearchCursor")) as new_cursor,
              observation_cursor((*scope, "old"), receipt.get("oldSearchCursor")) as old_cursor):
            return cloud.restoration_observation(frozen, restored, preserved, receipt, new_cursor, old_cursor)
    except (SearchObservationPending, *CLOUD_ERRORS):
        return "verifying_restoration"
    except VersionConflict:
        return "review"


def observe_approved(cloud, lib, path, generation, manifest, search_cursor=None, *, in_flight=False,
                     inventory=None, manifest_versions=(), check_successor=False, read_inventory=None):
    def check_inventory():
        current = inventory if inventory is not None else read_inventory()
        if not current.complete:
            return False
        source = current.sources.get(path)
        if not source or source["generation"] != generation:
            return True  # An older listing lacks evidence about this approved generation.
        verdict = current.classify(source)
        if verdict.get("reasonCode") == "parse_failure":
            raise DocumentParseFailure(verdict["reason"])
        # A live GET and search hit may precede a paged list entry.
        return verdict["registrationStatus"] == "eligible" or current.confirms_registration(path, generation, manifest)

    inventory_check = check_inventory if inventory is not None or read_inventory is not None else None
    try:
        if in_flight:
            verify_source_and_manifests(cloud, path, generation, manifest_versions)
            cloud.current_document(manifest, allow_self_parent=True)
            if inventory_check:
                inventory_check()
            found = False  # Only the worker can close an accepted import.
        else:
            with observation_cursor((lib.id, path, generation, manifest_fingerprint(manifest)), search_cursor) as cursor:
                try:
                    found = verified_now(cloud, path, generation, manifest, allow_self_parent=True, search_cursor=cursor,
                                         manifest_versions=manifest_versions, check_inventory=inventory_check)
                except SourceVersionChanged:
                    if check_successor:
                        from app.repositories.material_lineage import retired_by
                        operation = retired_by(cloud.storage, lib, {"path": path, "generation": generation, "docId": manifest["id"]})
                        if operation:
                            return {"registrationStatus": "superseded", "supersededBy": operation}
                    raise
    except DocumentParseFailure as exc:
        return {"registrationStatus": "failed", "reasonCode": "parse_failure", "reason": str(exc)}
    except (SearchObservationPending, *CLOUD_ERRORS):
        return {"registrationStatus": "waiting", "retryable": True,
                "reason": "検索結果を確認しています。"}
    except VersionConflict as exc:
        return {"registrationStatus": "review", "reasonCode": "identity_conflict", "reason": str(exc)}
    return ({"registrationStatus": "registered", "reason": ""} if found else
            {"registrationStatus": "waiting", "retryable": True, "reason": ""})


def approved_row(ctx, record, key):
    entry = record["entries"][key]
    if entry.get("row"):
        return entry["row"]
    return ctx.row(entry) if entry.get("sha256") else None


def approved_manifest_version(ctx, record, key):
    entry = record["entries"][key]
    if entry["status"] == "verified" and (entry.get("manifestCleaned") or record.get("manifestCleaned")):
        return None
    if entry.get("manifestGeneration"):
        return ctx.manifest(entry)[1], entry["manifestGeneration"]
    if record.get("manifestGeneration"):
        return ctx.manifest_version(record, key)
    if entry["status"] == "verified":
        # Legacy receipt validation permits a verified row while the batch
        # itself is preparing. The saved row alone is not manifest proof.
        return None, None
    return None
