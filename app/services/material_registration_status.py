"""Read-only observation of a previously approved, version-pinned search document."""
from collections import OrderedDict
from contextlib import contextmanager
from threading import Lock

from app.domain.material_originals import manifest_fingerprint
from app.domain.rag_versions import SearchObservationPending, VersionConflict
from app.repositories.material_catalog import CLOUD_ERRORS
from app.repositories.material_registration import DocumentParseFailure
from app.services.existing_material_registrations import verified_now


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


def observe_approved(cloud, lib, path, generation, manifest, search_cursor=None, *, in_flight=False, inventory=None):
    try:
        if in_flight:
            # Surface a known parser or ownership error while the Job is still
            # saving its receipt. Only the worker can close an active import.
            cloud.check_generation({"targetPath": path}, generation)
            cloud.current_document(manifest, allow_self_parent=True)
            return {"registrationStatus": "waiting", "retryable": True, "reason": ""}
        # Only the Job writes durable progress. Re-check the recorded hit page
        # against Vertex even when the same operation is read again.
        with observation_cursor((lib.id, path, generation, manifest_fingerprint(manifest)), search_cursor) as cursor:
            found = verified_now(cloud, path, generation, manifest, allow_self_parent=True, search_cursor=cursor)
        if found and inventory is not None:
            source = inventory.sources.get(path)
            if not inventory.complete:
                found = False
            elif source and source["generation"] == generation:
                verdict = inventory.classify(source)
                if verdict.get("reasonCode") == "parse_failure":
                    raise DocumentParseFailure(verdict["reason"])
                # The list can lag the live document GET after an import. An
                # unlisted row has no contradictory evidence, but another ID,
                # source or citation in this inventory must block completion.
                if verdict["registrationStatus"] != "eligible":
                    found = inventory.confirms_registration(path, generation, manifest)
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
