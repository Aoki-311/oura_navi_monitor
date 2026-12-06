"""Derive one reviewed edition from its pinned predecessor and staged upload."""
from copy import deepcopy
from pathlib import PurePosixPath
from unicodedata import normalize
from urllib.parse import quote, unquote

from pydantic import ValidationError

from app.domain.production_rag.registry import edition_registry, production_registry
from app.domain.production_rag.wire import EntityRegistrySnapshot, SourceOwnershipError, validate_source_ownership_preflight
from app.domain.rag_versions import (
    LIBRARIES, SHAREPOINT_PATH, VersionConflict, checked_citation_link, compact_lcs_ownership, digest,
)
from app.services.material_manifests import MISW_SHAREPOINT_PATH, build_registration_row
from app.services.rag_uploads import rebind_lcs_ownership


CLASSIFICATION = {
    "category": "カテゴリー", "sub_category": "サブカテゴリー", "document_class": "文書分類",
    "document_class_label": "文書分類名", "document_purpose": "資料の用途",
    "business_domain": "業務領域", "business_domain_label": "業務領域名",
    "document_linkage_policy": "資料の関連付け方針", "document_linkage_scope": "資料の適用範囲",
    "retrieval_tags": "検索タグ",
}
PRODUCTS = {
    "product_names": "製品名", "product_name_officials": "正式製品名", "product_codes": "製品コード",
    "product_scope_label": "対象製品", "product_scope_kind": "製品範囲の区分",
    "representative_product_codes": "代表製品コード", "applicable_product_codes": "対象製品コード",
    "product_groups": "製品グループ", "product_types": "製品の種類", "product_type_codes": "製品種別コード",
    "canonical_families": "製品ファミリー", "canonical_family_codes": "製品ファミリーコード",
    "sale_names": "販売名", "sale_name_aliases": "販売名の別名",
    "product_anchor_level": "製品の特定範囲", "product_anchor_confidence": "製品の特定確度",
    "answer_group_keys": "回答グループ", "answer_group_key_normalized": "回答グループの統一表記",
}
# Dates, edition labels and notes describe the old bytes. Show their removal.
EDITION_SPECIFIC = {"publish_date": "公開日", "document_revision_date": "改訂日",
                    "document_revision_label": "版の表記", "source_note": "旧版の注記"}
LINKS = {"url": "引用リンク", "source_url": "原文リンク"}


def _citation(lib, old, staged, fallback):
    meta = old["structData"]
    links = [meta[key] for key in LINKS if meta.get(key) not in (None, "")]
    prefix = (SHAREPOINT_PATH if lib.bu == "lcs" else MISW_SHAREPOINT_PATH) + lib.folder + "/"
    new_name = PurePosixPath(staged["targetPath"]).name
    if not links:
        checked_citation_link(fallback, prefix, new_name)
        return fallback, "保存先から生成（リンク先は未確認）"
    old_name = PurePosixPath(staged["old"]["path"]).name
    checked = [checked_citation_link(url, prefix, old_name) for url in links]
    identity = {normalize("NFC", unquote(link.path)).casefold() for link in checked}
    if len(identity) != 1:
        raise VersionConflict("旧版の引用リンクと原文リンクが別の資料を指しています。")
    if normalize("NFC", old_name).casefold() == normalize("NFC", new_name).casefold():
        return links[0], None
    link = checked[0]
    directory = link.path.rsplit("/", 1)[0]
    updated = link._replace(path=directory + "/" + quote(new_name, safe="")).geturl()
    checked_citation_link(updated, prefix, new_name)
    return updated, "旧版と同じフォルダーで新版のファイル名から生成（リンク先は未確認）"


def _check_predecessor_ownership(lib, old):
    meta = old["structData"]
    try:
        ref = EntityRegistrySnapshot.model_validate(meta["source_ownership"]["registry_ref"])
        known = (production_registry(), production_registry(historical=True), edition_registry())
        registry = next((item for item in known if item.snapshot == ref), None)
        if registry is None:
            raise VersionConflict("旧版の製品の帰属情報で使われた製品台帳を確認できません。")
        ownership = validate_source_ownership_preflight(old, registry=registry)
    except (TypeError, KeyError, ValidationError, SourceOwnershipError) as exc:
        raise VersionConflict("旧版の製品の帰属情報を検証できません。") from exc
    proven = ownership.provenance
    if (proven.source_id != old["id"] or proven.doc_id != old["id"] or proven.uri != old["content"]["uri"]
            or proven.source_scope != LIBRARIES[lib.id].scope or proven.title != meta.get("title")
            or proven.product_scope_label != meta.get("product_scope_label", "")
            or proven.document_linkage_scope != meta.get("document_linkage_scope", "")):
        raise VersionConflict("製品の帰属情報が選択した旧版に対応していません。")
    return ownership


def _values(fields, before, after):
    return [{"key": key, "label": label, "before": before.get(key), "after": after.get(key),
             "changed": before.get(key) != after.get(key)} for key, label in fields.items()
            if key in before or key in after]


def _owner_fields(meta):
    envelope = meta.get("source_ownership")
    if not envelope:
        return {}
    owner = (envelope.get("owner") or {}).get("identity") or {}
    def name(identity):
        return " / ".join(str(v) for v in (identity.get("official_name") or identity.get("sale_name"),
                                           identity.get("product_code") or identity.get("entity_id")) if v)
    status = {"resolved": "確定", "unresolved": "未確定", "ambiguous": "候補が複数"}
    fields = {"resolution": status[envelope.get("resolution_status", "unresolved")]}
    if owner:
        fields["owner"] = name(owner)
    if envelope.get("related_entities"):
        roles = {"same_entity_alias": "同じ製品の別名", "sibling": "同系列", "component": "構成品",
                 "compatible": "適合品", "family": "製品ファミリー", "mentioned_only": "記載のみ"}
        fields["related"] = [f"{name(item['identity'])}（{roles[item['role']]}）"
                             for item in envelope["related_entities"]]
    return fields


def replacement_metadata(lib, staged, old_document, *, legacy_ownership_fields=False):
    """The worker derives both the preview and actual manifest from this same row."""
    path = staged["targetPath"]
    row = build_registration_row(lib, staged, path, old_document, replacing_original=True)
    source = old_document.get("structData")
    if not isinstance(source, dict):
        raise VersionConflict("旧版の登録情報を確認できません。")
    meta = row["structData"]
    for key in ("space_id", "source_scope", "rag_alias"):
        if key in source and source[key] != meta.get(key):
            raise VersionConflict("旧版の登録情報と選択した資料庫の範囲が一致しません。")
    for key in (*CLASSIFICATION, *PRODUCTS):
        if key in source:
            meta[key] = deepcopy(source[key])
    citation, generated_from = _citation(lib, old_document, staged, meta["url"])
    meta.update(url=citation, source_url=citation)
    if lib.bu == "lcs":
        reader = LIBRARIES[lib.id]
        inherited = None
        if "source_ownership" in source:
            verified = _check_predecessor_ownership(lib, old_document)
            if verified.registry_ref == edition_registry().snapshot:
                inherited = verified
            meta["source_ownership"] = deepcopy(source["source_ownership"])
        else:
            meta.pop("source_ownership")
        try:
            rebind_lcs_ownership(meta, reader, row["id"], meta["title"], row["content"]["uri"],
                                 inherited=inherited)
        except (ValidationError, SourceOwnershipError) as exc:
            raise VersionConflict("新版に引き継ぐ製品の帰属情報を確認できません。") from exc
        if not legacy_ownership_fields:
            meta["source_ownership"] = compact_lcs_ownership(meta["source_ownership"])
        reader.validate_document(row, row["id"], replacement_citation=citation, inherited_ownership=inherited)
    elif "source_ownership" in source:
        raise VersionConflict("この資料庫では旧版の製品帰属の登録形式を確認できません。")

    fields = _values({"resolution": "帰属の判定", "owner": "帰属先の製品", "related": "関連製品"},
                     _owner_fields(source), _owner_fields(meta))
    links = _values({**LINKS, "source_url_status": "リンクの確認状態", "title": "引用時のタイトル"}, source, meta)
    if generated_from:
        links.append({"key": "link_basis", "label": "リンクの登録方法",
                      "before": "旧版の登録リンク" if source.get("url") or source.get("source_url") else None,
                      "after": generated_from, "changed": True})
    groups = [
        {"key": "classification", "fields": _values({**CLASSIFICATION, **EDITION_SPECIFIC}, source, meta)},
        {"key": "products", "fields": fields + _values(PRODUCTS, source, meta)},
        {"key": "links", "fields": links},
    ]
    return row, {"digest": digest([old_document["id"], staged["old"], row, groups]), "groups": groups}
