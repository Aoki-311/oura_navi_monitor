"""Print the changes to apply to a copy of a reviewed 88e2447 web revision."""
import argparse
import json
from pathlib import Path
import re

from app.iap_job_contract import PROJECT_NUMBER, REGION, WEB_SERVICE
from app.material_registration_contract import (
    FEATURE_FLAGS, PAUSABLE_MATERIAL_IMAGE, PAUSED_LEGACY_ARGS, PAUSED_LEGACY_COMMAND,
    material_web_container, resolved_monitor_image,
)


def pause_settings(revision):
    metadata = revision.get("metadata") or {}
    labels = metadata.get("labels") or {}
    name = metadata.get("name") or ""
    if (not re.fullmatch(re.escape(WEB_SERVICE) + r"-[a-z0-9-]+", name)
            or metadata.get("namespace") != PROJECT_NUMBER
            or labels.get("serving.knative.dev/service") != WEB_SERVICE
            or labels.get("cloud.googleapis.com/location") != REGION):
        raise ValueError("Expected the Monitor revision readback from the release project and region")
    status = revision.get("status") or {}
    container = material_web_container(revision.get("spec") or {}, status=status)
    image = resolved_monitor_image(container.get("image"), status.get("imageDigest"))
    if image != PAUSABLE_MATERIAL_IMAGE:
        raise ValueError("These pause settings require the reviewed 88e2447 image")
    keys = [item["name"] for item in container.get("env") or [] if item["name"].upper() in FEATURE_FLAGS]
    if len(keys) != len(set(keys)) or any(key not in FEATURE_FLAGS for key in keys):
        raise ValueError("Resolve duplicate or mixed-case material switches before preparing the revision")
    return {"baseRevision": name, "image": image, "command": PAUSED_LEGACY_COMMAND,
            "args": PAUSED_LEGACY_ARGS, "updateEnv": dict.fromkeys(sorted(FEATURE_FLAGS), "false")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--revision-file", required=True, type=Path,
                        help="Local JSON from gcloud run revisions describe --format=json")
    args = parser.parse_args()
    try:
        settings = pause_settings(json.loads(args.revision_file.read_text(encoding="utf-8")))
    except (ValueError, OSError, TypeError, KeyError, AttributeError) as exc:
        parser.exit(2, f"Cannot prepare pause settings: {exc}\n")
    print(json.dumps(settings, indent=2))


if __name__ == "__main__":
    main()
