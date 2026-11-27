"""Entry point for the production Monitor document-maintenance Cloud Run Job."""
import argparse
import json
import os

import requests

from app.services.rag_commands import Commands, JOB


def read_only_preflight():
    from app.domain.rag_versions import LIBRARIES
    from app.repositories.rag_versions import VersionJournal, VertexLibrary
    journal = VersionJournal()
    stores = []
    for library in LIBRARIES.values():
        vertex = VertexLibrary(library)
        vertex.verify_reader()
        response = vertex.http.get(vertex.base + vertex.docs, params={"pageSize": 1, "fields": "nextPageToken"}, timeout=12)
        response.raise_for_status()
        journal.current(library.id)
        stores.append(library.id)
    acl = vertex.http.post(f"https://run.googleapis.com/v2/{JOB}:testIamPermissions",
                           json={"permissions": ["run.jobs.run"]}, timeout=12)
    acl.raise_for_status()
    if "run.jobs.run" not in acl.json().get("permissions", []):
        raise RuntimeError("document worker cannot schedule its continuation")
    return {"readOnly": True, "libraries": stores, "canWakeJob": True}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preflight", action="store_true", help="read the registered sources and inspect worker permissions")
    args = parser.parse_args(argv)
    if os.environ.get("CLOUD_RUN_JOB") != JOB.rsplit("/", 1)[-1]:
        raise RuntimeError("資料の操作は本番用の指定 Job に限ります")
    response = requests.get(
        "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/email",
        headers={"Metadata-Flavor": "Google"}, timeout=3,
    )
    response.raise_for_status()
    if response.text.strip() != "oura-navi-monitor@lcs-developer-483404.iam.gserviceaccount.com":
        raise RuntimeError("資料管理 Job の実行サービスアカウントを確認してください")
    if args.preflight:
        print(json.dumps(read_only_preflight()))
    else:
        Commands().drain()


if __name__ == "__main__":
    main()
