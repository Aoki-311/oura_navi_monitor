"""Registry lookup used by the production wire preflight's canonical equality check."""
from functools import lru_cache
import json
from pathlib import Path

from .wire import EntityIdentity, EntityRegistryError, EntityRegistrySnapshot, EntityRegistryVersionMismatch


class FrozenRegistry:
    def __init__(self, contract):
        self.snapshot = EntityRegistrySnapshot.model_validate(contract["registry_ref"])
        identities = (EntityIdentity.model_validate(row) for row in contract["identities"])
        self.identities = {row.entity_id: row for row in identities}
        if len(self.identities) != self.snapshot.active_entity_count:
            raise ValueError("reader registry is incomplete")

    def validate_identity(self, identity):
        # The upstream wire validator requires full equality to this canonical
        # record. A successful equal match necessarily has the same entity_id.
        if identity.entity_id not in self.identities:
            raise EntityRegistryError("unknown entity")
        return self.identities[identity.entity_id]

    def assert_compatible(self, snapshot):
        if snapshot != self.snapshot:
            raise EntityRegistryVersionMismatch("entity_registry_snapshot_mismatch")


@lru_cache(maxsize=2)
def production_registry(*, historical=False):
    contract = json.loads(Path(__file__).with_name("registry.json").read_text(encoding="utf-8"))
    if historical:
        contract["registry_ref"] = contract["recovery"]["registry_ref"]
    return FrozenRegistry(contract)


@lru_cache(maxsize=1)
def edition_registry():
    """Reviewed source package for indexed editions. It extends all 64 reader identities unchanged."""
    contract = json.loads(Path(__file__).with_name("edition_registry.json").read_text(encoding="utf-8"))
    contract["identities"] = [*production_registry().identities.values(), *contract["additional_identities"]]
    return FrozenRegistry(contract)
