"""Stage the first-upgrade recovery reader without moving public traffic or tags."""
import json
from pathlib import Path
import tempfile

if __package__:
    from .csv_rollback import BASE_SHA, REGION, SERVICE, environment, fallback_name, version
    from .verify_service_access_contract import traffic_planes
else:
    from csv_rollback import BASE_SHA, REGION, SERVICE, environment, fallback_name, version
    from verify_service_access_contract import traffic_planes


def stage(gcloud, manifest, image, recovery_build_id):
    name = fallback_name(manifest)
    account = manifest["webServiceAccount"]
    def traffic():
        service = gcloud("run", "services", "describe", SERVICE, f"--region={REGION}")
        return traffic_planes(service, label=SERVICE)

    before = traffic()
    for plane in before.values():
        stable = [(row["revisionName"], row["percent"]) for row in plane if row["percent"]]
        candidates = [row["revisionName"] for row in plane if row.get("tag") == "candidate"]
        if stable != [(manifest["previousRevision"], 100)] or candidates != [manifest["revision"]]:
            raise ValueError("recovery preparation needs the original stable route and the pinned candidate tag")

    candidate = version(gcloud, manifest["revision"])
    if (candidate["spec"].get("serviceAccountName") != account
            or manifest["image"] not in (candidate["spec"]["containers"][0].get("image"), candidate["status"].get("imageDigest"))):
        raise ValueError("recovery preparation must match the candidate runtime")
    env = environment(candidate)
    env.pop("MONITOR_RAG_COMMAND_FENCE", None)
    existing = gcloud("run", "revisions", "list", f"--service={SERVICE}", f"--filter=metadata.name={name}", f"--region={REGION}")
    if not existing:
        with tempfile.TemporaryDirectory() as tmp_dir:
            env_file = Path(tmp_dir) / "env.yaml"
            env_file.write_text(json.dumps(env), encoding="utf-8")  # JSON is a valid YAML mapping and preserves all string values.
            labels = {"git-sha": manifest["gitSha"], "csv-rollback": BASE_SHA[:7], "csv-build-id": recovery_build_id}
            gcloud("run", "deploy", SERVICE, f"--image={image}", f"--region={REGION}", "--platform=managed",
                   f"--service-account={account}", "--no-traffic", f"--revision-suffix={name[len(SERVICE)+1:]}",
                   f"--env-vars-file={env_file}", "--remove-secrets=MONITOR_IDENTITY_HMAC_KEY",
                   "--update-labels=" + ",".join(f"{key}={value}" for key, value in labels.items()), timeout=660)
    target = version(gcloud, name)
    if (target["metadata"]["labels"].get("csv-build-id") != recovery_build_id
            or target["spec"]["containers"][0].get("image") != image
            or target["spec"].get("serviceAccountName") != account or before != traffic()):
        raise ValueError("staged recovery identity, build or original routes differ")
