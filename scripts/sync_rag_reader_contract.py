"""Reproduce Monitor's import validator from a reviewed local LCS Git commit.

Never imports from the LCS working tree or connects to cloud services. The
output consists only of the original wire validation code and normalized
active entity identities needed by that code.
"""
import argparse
import ast
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

REVIEWED_COMMIT = "e4e74d48c40638eba8d4216af082acea0adb05df"
MANIFEST_COMMIT = "629c5267806b9741530f20c20d0a0a13c9aebf85"
REGISTRY = "backend/src/lcs_core/governance/entity_registry.py"
WIRE = "backend/src/lcs_core/orchestration/tmcs_v3/source_ownership.py"
PACKAGE = "backend/config/tmcs_ontology_runtime/"
DEST = Path(__file__).resolve().parents[1] / "app/domain/production_rag"
REGISTRY_TYPES = {"EntityRegistryError", "EntityRegistryVersionMismatch", "EntityIdentity",
                  "EntityResolutionStatus", "EntityKind", "EntityRegistrySnapshot"}
WIRE_OMIT = {"SourceOwnershipTransportStatus", "SourceOwnershipRuntimeOutcome",
             "has_source_ownership_transport", "_runtime_untrusted_ownership",
             "resolve_source_ownership_runtime_safe", "__all__"}


def fragments(source, select):
    lines = source.splitlines()
    selected = []
    for node in ast.parse(source).body:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef)):
            name = node.name
        elif isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
        else:
            continue
        if select(name):
            selected.append("\n".join(lines[node.lineno - 1:node.end_lineno]))
    return "\n\n\n".join(selected)


def generate(repo, package_commit, *, wire, package_directory=None):
    commit = REVIEWED_COMMIT
    def read(path, rev=REVIEWED_COMMIT):
        return subprocess.run(["git", "-C", str(repo), "show", f"{rev}:{path}"],
                              check=True, capture_output=True).stdout
    registry_source, wire_source = read(REGISTRY), read(WIRE)
    with TemporaryDirectory() as tmp:
        base = Path(tmp)
        path = base / "entity_registry.py"
        path.write_bytes(registry_source)
        spec = importlib.util.spec_from_file_location("lcs_reviewed_registry", path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        for filename in ("product_linkage_crosswalk.jsonl", "manifest.json",
                         "competitor_scope.jsonl", "product_component_relations.jsonl"):
            contents = ((package_directory / filename).read_bytes() if package_directory is not None
                        else read(PACKAGE + filename, package_commit))
            (base / filename).write_bytes(contents)
        registry = module.LegacyEntityRegistryV1.load(
            crosswalk_path=base / "product_linkage_crosswalk.jsonl",
            runtime_manifest_path=base / "manifest.json",
            competitor_scope_path=base / "competitor_scope.jsonl",
            component_relations_path=base / "product_component_relations.jsonl",
        )
        identities = []
        for identity in registry.identities:
            if registry.validate_identity(identity) != identity:
                raise ValueError(f"Not canonical: {identity.entity_id}")
            identities.append(identity.model_dump(mode="json", exclude_defaults=True))
        data = {"commit": package_commit, "registry_ref": registry.snapshot.model_dump(mode="json"),
                "identities": identities}
    filename = "registry.json" if wire else "recovery_registry.json"
    files = {filename: json.dumps(data, indent=2, ensure_ascii=False) + "\n"}
    if not wire:
        return files
    header = f'''"""Import-only wire validator extracted from lcs-rag-app {commit}.
Regenerate from the LCS repository with scripts/sync_rag_reader_contract.py.
"""
from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any, Literal, Mapping, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

if TYPE_CHECKING:
    from .registry import FrozenRegistry as LegacyEntityRegistryV1

'''
    files["wire.py"] = header + "\n\n\n".join([
                # Monitor uses Pydantic 2.11. The three upstream exclude_if callbacks
                # govern serialization only and never affect comparison or validation.
                fragments(registry_source.decode(), REGISTRY_TYPES.__contains__).replace(
                    ', exclude_if=lambda value: not value', ''),
                fragments(wire_source.decode(), lambda name: name not in WIRE_OMIT)]) + "\n"
    return files


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--repo", type=Path, required=True)
    p.add_argument("--write", action="store_true", help="replace the checked-in contract")
    p.add_argument("--edition-package", type=Path, help="verify the 66-entity source package for existing editions")
    args = p.parse_args()
    files = generate(args.repo, REVIEWED_COMMIT, wire=True)
    historical = json.loads(generate(args.repo, MANIFEST_COMMIT, wire=False)["recovery_registry.json"])
    current = json.loads(files["registry.json"])
    if historical.pop("identities") != current["identities"]:
        p.error("The archived and current canonical identities now differ; review the recovery contract")
    current["recovery"] = historical
    files["registry.json"] = json.dumps(current, indent=2, ensure_ascii=False) + "\n"
    if args.edition_package:
        edition = json.loads(generate(args.repo, None, wire=False, package_directory=args.edition_package)["recovery_registry.json"])
        ref = edition["registry_ref"]
        expected = {**current["registry_ref"], "active_entity_count": 66, "active_product_entity_count": 51,
                    "governed_relationship_count": 264,
                    "crosswalk_sha256": "eacfb27b6735c3032d534e131c98abbd4af2144784680cd531902dc1a283021b"}
        if ref != expected:
            p.error("Unexpected edition registry snapshot")
        old = {row["entity_id"]: row for row in edition["identities"]}
        for identity in current["identities"]:
            if old.pop(identity["entity_id"], None) != identity:
                p.error("Edition package does not extend the same canonical identities")
        archive = {"registry_ref": ref, "additional_identities": list(old.values())}
        files["edition_registry.json"] = json.dumps(archive, indent=2, ensure_ascii=False) + "\n"
    for name, content in files.items():
        path = DEST / name
        if args.write:
            path.write_text(content, encoding="utf-8")
        elif content != path.read_text(encoding="utf-8"):
            p.error(f"Reader contract drift: {path.name}")


if __name__ == "__main__":
    main()
