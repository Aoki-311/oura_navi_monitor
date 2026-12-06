"""Evidence shared by registration, replacement, restoration and their read-only views."""
from app.domain.rag_versions import DocumentParseFailure, SearchObservationPending, VersionConflict


class SourceVersionChanged(VersionConflict):
    """The approved object generation is absent at its live path."""


def proof_reason_code(error):
    return "parse_failure" if isinstance(error, DocumentParseFailure) else "identity_conflict"


def verify_source_and_manifests(cloud, path, generation, manifest_versions):
    try:
        cloud.check_generation({"targetPath": path}, generation)
    except VersionConflict as exc:
        raise SourceVersionChanged(str(exc)) from exc
    for manifest_path, approved_generation in manifest_versions:
        if not manifest_path or not approved_generation:
            raise VersionConflict("過去の受付に、この資料を登録した manifest の版が記録されていません。登録内容を確認してください。")
        current = cloud.storage.metadata(manifest_path)
        if not current or str(current["generation"]) != approved_generation:
            raise VersionConflict("確認した manifest が変更されています。登録内容を確認してください。")


def verified_now(cloud, path, generation, row, *, allow_self_parent=True, search_cursor=None, manifest_versions=(),
                 check_inventory=None):
    """A hit counts only for the same approved input versions and exact indexed document."""
    verify_source_and_manifests(cloud, path, generation, manifest_versions)
    found = False
    if cloud.current_document(row, allow_self_parent=allow_self_parent):
        try:
            found = cloud.index.searchable(row) if search_cursor is None else cloud.index.searchable(row, cursor=search_cursor)
        except SearchObservationPending:
            pass
    if check_inventory is not None:
        # Check conflicts even when search is behind. A listing may itself take
        # time, so only then re-read the exact document and both approved inputs.
        listed = check_inventory()
        found = found and listed
    if found:
        found = cloud.current_document(row, allow_self_parent=allow_self_parent)
    verify_source_and_manifests(cloud, path, generation, manifest_versions)
    return found
