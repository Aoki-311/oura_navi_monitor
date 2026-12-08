"""Bind a deletion choice to one live Storage version and one scoped search document."""
from datetime import datetime, timezone

from app.domain.material_originals import DOCUMENT_ID, GENERATION, OriginalIndex, manifest_fingerprint
from app.domain.rag_versions import SEARCH_PROJECT_NUMBER, VersionConflict, digest, replacement_metadata_supported, stored_document_metadata


def deletion_hierarchy_issue(index, doc_id):
    if doc_id in getattr(index, "parents_with_children", ()):
        return "別の資料がこの文書IDを親文書として使用しているため削除できません。"
    return ""


def deletion_source_issue(source, *, now=None):
    if not isinstance(source, dict) or not all(
            GENERATION.fullmatch(str(source.get(key, ""))) for key in ("generation", "metageneration")):
        return "GCSバージョンまたは保護設定を確認できません。再読み込みしてください。"
    tags = source.get("metadata", {})
    if not isinstance(tags, dict):
        return "原本の保護設定を確認できません。"
    if (source.get("temporaryHold", False) is not False or source.get("eventBasedHold", False) is not False
            or "monitor-import-hold" in tags):
        return "原本が保護されているため削除できません。"
    deadlines = []
    if "retentionExpirationTime" in source:
        deadlines.append(source["retentionExpirationTime"])
    if "retention" in source:
        retention = source["retention"]
        if not isinstance(retention, dict) or retention.get("mode") not in {"Locked", "Unlocked"}:
            return "原本の保持期限を確認できません。"
        deadlines.append(retention.get("retainUntilTime"))
    for deadline in deadlines:
        try:
            expiry = datetime.fromisoformat(deadline.replace("Z", "+00:00"))
            if expiry.tzinfo is None:
                raise ValueError
        except (ValueError, TypeError, AttributeError):
            return "原本の保持期限を確認できません。"
        if expiry > (now or datetime.now(timezone.utc)):
            return "原本の保持期間中は削除できません。"
    return ""


def deletion_evidence_issue(evidence, uri, doc_id, generation):
    if not DOCUMENT_ID.fullmatch(doc_id) or not evidence or evidence.uri != uri or not evidence.scope_matches:
        return "文書ID、資料庫と原本の保存先が一致しません。"
    if evidence.metadata_issue:
        return evidence.metadata_issue
    if not evidence.ownership_valid:
        return "製品の帰属情報を確認できません。"
    if evidence.generation != "" and evidence.generation != generation:
        return "検索登録に記録されたGCSバージョンが、選択した版と一致しません。"
    return ""


def deletion_document_issue(document, lib, path, doc_id, *, generation=None):
    if not isinstance(document, dict) or document.get("id") != doc_id or not isinstance(doc_id, str):
        return "対象の文書IDを確認できません。"
    uri = f"gs://{lib.bucket}/{path}"
    content = document.get("content")
    prefixes = (lib.resource, lib.resource.replace("projects/lcs-general/", f"projects/{SEARCH_PROJECT_NUMBER}/"))
    if (not isinstance(content, dict) or content.get("uri") != uri or document.get("name") not in {
            f"{prefix}/branches/{branch}/documents/{doc_id}" for prefix in prefixes for branch in ("0", "default_branch")}):
        return "文書ID、資料庫と原本の保存先が一致しません。"
    if not replacement_metadata_supported(document, allowed_self_parent=doc_id):
        return "親文書、アクセス制限、または検索スキーマが通常の登録と異なるため削除できません。"
    try:
        metadata = stored_document_metadata(document)
    except VersionConflict as exc:
        return str(exc)
    index = OriginalIndex()
    index.observe(lib, path, uri, doc_id, metadata, (), valid_name=True, content=content)
    return deletion_evidence_issue(index.documents[doc_id], uri, doc_id, generation)


def deletion_binding(lib, path, generation, metageneration, fingerprint):
    return digest([lib.bu, lib.id, lib.bucket, path, generation, metageneration, fingerprint])


def deletion_selection(source, document, lib):
    row = {**document, "structData": stored_document_metadata(document)}
    return deletion_binding(lib, source["name"], str(source["generation"]), str(source["metageneration"]),
                            manifest_fingerprint(row))
