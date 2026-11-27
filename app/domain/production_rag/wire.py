"""Import-only wire validator extracted from lcs-rag-app e4e74d48c40638eba8d4216af082acea0adb05df.
Regenerate from the LCS repository with scripts/sync_rag_reader_contract.py.
"""
from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any, Literal, Mapping, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

if TYPE_CHECKING:
    from .registry import FrozenRegistry as LegacyEntityRegistryV1

EntityResolutionStatus = Literal["resolved", "ambiguous", "unresolved"]


EntityKind = Literal["product", "competitor_company"]


class EntityRegistryError(RuntimeError):
    """The governed entity package is missing or structurally invalid."""


class EntityRegistryVersionMismatch(EntityRegistryError):
    """A manifest was built against a different governed registry snapshot."""


class EntityIdentity(BaseModel):
    """One governed entity; its names are references, not extra entities."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["entity_identity_v1"] = "entity_identity_v1"
    entity_id: str
    entity_kind: EntityKind = "product"
    canonical_entity_namespace: str = Field(default="")
    canonical_entity_kind: str = Field(default="")
    product_code: str = ""
    jan_code: str = ""
    answer_group_id: str = ""
    family_id: str = ""
    official_name: str = ""
    sale_name: str = ""
    # Origin of the already-read record, not a generated file/download link.
    source_uri: str = Field(default="")
    governed_aliases: tuple[str, ...] = ()
    resolution_status: Literal["resolved"] = "resolved"
    confidence: Literal[1.0] = 1.0
    lineage: tuple[str, ...] = ("product_linkage_crosswalk",)

    @model_validator(mode="after")
    def _requires_a_stable_entity_key(self) -> Self:
        if not self.entity_id.strip():
            raise ValueError("governed entity requires entity_id")
        return self


class EntityRegistrySnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["entity_registry_snapshot_v1"] = (
        "entity_registry_snapshot_v1"
    )
    package_name: str
    package_version: str
    crosswalk_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    active_entity_count: int = Field(gt=0)
    active_product_entity_count: int = Field(default=0, ge=0)
    active_competitor_entity_count: int = Field(default=0, ge=0)
    competitor_scope_sha256: str = ""
    competitor_aliases_sha256: str = ""
    component_relations_sha256: str = ""
    governed_relationship_count: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def _hashes_are_empty_or_sha256(self) -> Self:
        for field_name in (
            "competitor_scope_sha256",
            "competitor_aliases_sha256",
            "component_relations_sha256",
        ):
            value = getattr(self, field_name)
            if value and not re.fullmatch(r"[0-9a-f]{64}", value):
                raise ValueError(f"{field_name} must be empty or SHA-256")
        return self


SourceEntityRole = Literal[
    "owner",
    "same_entity_alias",
    "sibling",
    "component",
    "compatible",
    "family",
    "mentioned_only",
]


SourceOwnershipResolutionReason = Literal[
    "",
    "exact_product_scope",
    "exact_competitor_scope",
    "ambiguous_product_scope",
    "blank_product_scope",
    "non_entity_scope",
    "ungoverned_competitor_scope",
    "unknown_product_scope",
    "transport_untrusted",
]


RegistryRef = EntityRegistrySnapshot


class SourceOwnershipError(ValueError):
    """Base class for ownership transport failures."""


class SourceOwnershipSchemaError(SourceOwnershipError):
    """The transport envelope is absent from its declared schema."""


class SourceOwnershipMissingEnvelope(SourceOwnershipSchemaError):
    """Generation/import preflight requires an ownership envelope."""


class SourceOwnershipUnknownSchema(SourceOwnershipSchemaError):
    """The envelope declares an unsupported wire schema."""


class SourceOwnershipRegistryMismatch(SourceOwnershipSchemaError):
    """The envelope was generated against another registry snapshot."""


class SourceOwnershipInvalidEnvelope(SourceOwnershipSchemaError):
    """The envelope is present but violates the wire contract."""


class SourceOwnershipEnvelopeConflict(SourceOwnershipError):
    """Multiple transport projections disagree about the same envelope."""


class SourceEntityAssociation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    identity: EntityIdentity
    role: SourceEntityRole
    confidence: float = Field(default=0.0, gt=0.0, le=1.0)
    basis: str
    lineage: tuple[str, ...] = ()


class SourceProvenance(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source_id: str = ""
    doc_id: str = ""
    chunk_id: str = ""
    source_scope: str = ""
    product_scope_label: str = ""
    document_linkage_scope: str = ""
    title: str = ""
    uri: str = ""
    lineage: tuple[str, ...] = ()


def _identity_key(identity: EntityIdentity) -> tuple[str, str]:
    if identity.product_code:
        return ("product_code", identity.product_code)
    return ("entity_id", identity.entity_id)


class SourceOwnership(BaseModel):
    """One stable source owner plus explicitly typed non-owner relations."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["source_ownership_v1"] = "source_ownership_v1"
    provenance: SourceProvenance = Field(default_factory=SourceProvenance)
    registry_ref: RegistryRef | None = None
    owner: SourceEntityAssociation | None = None
    related_entities: tuple[SourceEntityAssociation, ...] = ()
    resolution_status: EntityResolutionStatus = "unresolved"
    resolution_reason: SourceOwnershipResolutionReason = ""
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    lineage: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _ownership_state_is_consistent(self) -> Self:
        if self.resolution_status == "resolved":
            if self.owner is None:
                raise ValueError("resolved ownership requires owner")
            if self.owner.role != "owner":
                raise ValueError("SourceOwnership.owner must use role='owner'")
            if self.confidence != self.owner.confidence:
                raise ValueError(
                    "ownership confidence must equal owner confidence"
                )
        else:
            if self.owner is not None:
                raise ValueError(
                    "ambiguous or unresolved ownership cannot declare owner"
                )
            if self.confidence != 0.0:
                raise ValueError(
                    "ownership without owner must have zero confidence"
                )
        if any(item.role == "owner" for item in self.related_entities):
            raise ValueError(
                "SourceOwnership.related_entities cannot contain role='owner'"
            )
        if self.owner is not None:
            owner_key = _identity_key(self.owner.identity)
            if any(
                _identity_key(item.identity) == owner_key
                for item in self.related_entities
            ):
                raise ValueError(
                    "source owner cannot also be a related entity"
                )
        related_keys = [
            _identity_key(item.identity) for item in self.related_entities
        ]
        if len(related_keys) != len(set(related_keys)):
            raise ValueError(
                "one source related entity cannot declare multiple roles"
            )
        return self

    @property
    def owner_entity(self) -> EntityIdentity | None:
        return self.owner.identity if self.owner is not None else None

    def to_transport_dict(self) -> dict[str, Any]:
        """Serialize only a complete manifest/import envelope."""

        if self.registry_ref is None:
            raise SourceOwnershipSchemaError(
                "source ownership transport requires registry_ref"
            )
        if not self.provenance.source_id or not self.provenance.uri:
            raise SourceOwnershipSchemaError(
                "source ownership transport requires source_id and uri"
            )
        return self.model_dump(mode="json")


def _transport_slots(
    source_row: Mapping[str, Any],
) -> list[tuple[str, Any]]:
    return [
        (location, container.get("source_ownership"))
        for location, container in (
            ("root", source_row),
            ("source_root_data", source_row.get("source_root_data")),
            ("source_struct_data", source_row.get("source_struct_data")),
            ("source_metadata_data", source_row.get("source_metadata_data")),
            ("structData", source_row.get("structData")),
            ("struct_data", source_row.get("struct_data")),
            ("metadata", source_row.get("metadata")),
        )
        if isinstance(container, Mapping) and "source_ownership" in container
    ]


def _transport_candidates(
    source_row: Mapping[str, Any],
) -> list[tuple[str, Mapping[str, Any]]]:
    out: list[tuple[str, Mapping[str, Any]]] = []
    for location, raw in _transport_slots(source_row):
        if not isinstance(raw, Mapping):
            raise SourceOwnershipInvalidEnvelope(
                f"{location}.source_ownership must be a mapping"
            )
        out.append((location, raw))
    return out


def _transport_candidate_locations(
    source_row: Mapping[str, Any],
) -> tuple[str, ...]:
    return tuple(location for location, _ in _transport_slots(source_row))


def _canonical_json(value: Mapping[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _validate_association(
    association: SourceEntityAssociation,
    *,
    registry: LegacyEntityRegistryV1,
) -> SourceEntityAssociation:
    try:
        canonical = registry.validate_identity(association.identity)
    except EntityRegistryError as exc:
        raise SourceOwnershipInvalidEnvelope(str(exc)) from exc
    if canonical != association.identity:
        raise SourceOwnershipInvalidEnvelope(
            "source ownership identity is not the canonical registry identity"
        )
    return association


def resolve_source_ownership(
    source_row: Mapping[str, Any],
    *,
    registry: LegacyEntityRegistryV1,
) -> SourceOwnership:
    """Validate exactly one canonical envelope from supported transport slots.

    With no envelope, the strict authority returns ``unresolved`` while leaving
    the evidence row untouched.  That state is diagnostic, never a verdict that
    the evidence is invalid or that an answer must be fail-closed.
    """

    candidates = _transport_candidates(source_row)
    if not candidates:
        return SourceOwnership(
            registry_ref=registry.snapshot,
            resolution_status="unresolved",
            confidence=0.0,
            lineage=("no_source_ownership_envelope",),
        )

    baseline = _canonical_json(candidates[0][1])
    conflicting_locations = [
        location
        for location, envelope in candidates[1:]
        if _canonical_json(envelope) != baseline
    ]
    if conflicting_locations:
        locations = ",".join(
            [candidates[0][0], *conflicting_locations]
        )
        raise SourceOwnershipEnvelopeConflict(
            f"conflicting source ownership envelopes: {locations}"
        )

    raw = dict(candidates[0][1])
    if raw.get("schema_version") != "source_ownership_v1":
        raise SourceOwnershipUnknownSchema(
            f"unsupported source ownership schema: {raw.get('schema_version')}"
        )
    try:
        ownership = SourceOwnership.model_validate(raw)
    except Exception as exc:
        raise SourceOwnershipInvalidEnvelope(
            "invalid source ownership envelope"
        ) from exc
    if ownership.registry_ref is None:
        raise SourceOwnershipInvalidEnvelope(
            "source ownership envelope lacks registry_ref"
        )
    try:
        registry.assert_compatible(ownership.registry_ref)
    except EntityRegistryVersionMismatch as exc:
        raise SourceOwnershipRegistryMismatch(str(exc)) from exc
    if ownership.owner is not None:
        _validate_association(ownership.owner, registry=registry)
    for related in ownership.related_entities:
        _validate_association(related, registry=registry)
    ownership.to_transport_dict()
    return ownership


def validate_source_ownership_preflight(
    source_row: Mapping[str, Any],
    *,
    registry: LegacyEntityRegistryV1,
) -> SourceOwnership:
    """Hard-fail generation/import validation for one transport row."""

    if not _transport_candidate_locations(source_row):
        raise SourceOwnershipMissingEnvelope(
            "source ownership envelope is required by preflight"
        )
    return resolve_source_ownership(source_row, registry=registry)
