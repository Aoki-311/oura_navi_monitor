"""Local subprocess fixtures for the two web versions sharing a Firestore and GCS emulator."""
import argparse
import json
import os
from pathlib import Path
import signal
from urllib.parse import urlsplit
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("storage", "candidate", "recovery"))
    parser.add_argument("state", type=Path)
    args = parser.parse_args()
    fs_host = os.environ["FIRESTORE_EMULATOR_HOST"]
    if not fs_host.startswith("127.0.0.1:") or not fs_host.split(":")[1].isdigit():
        raise ValueError("local Firestore emulator required")
    import e2e.export_storage_fixture as fixture
    if args.mode == "storage":
        files = fixture.local_export_files()
        (args.state / "csv-media-url").write_text(files.endpoint)
        signal.pause()
        return
    from app.repositories.export_files import ExportFiles
    import requests
    import uvicorn
    endpoint = (args.state / "csv-media-url").read_text()
    if urlsplit(endpoint).hostname != "127.0.0.1":
        raise ValueError("loopback GCS required")
    files = ExportFiles("monitor-export-browser", session=requests.Session(), endpoint=endpoint)
    if args.mode == "candidate":
        from e2e.local_browser_server import local_app
        fixture.local_export_files = lambda: files
        app = local_app(presentation="fresh")
        from app.dependencies import get_export_job_repository
        from e2e.legacy_export_snapshots import seed_legacy_exports
        repo = app.dependency_overrides[get_export_job_repository]()
        legacy = seed_legacy_exports(repo._client, repo._collection, files)
        (args.state / "csv-legacy-snapshots.json").write_text(json.dumps(legacy))
        (args.state / "csv-project").write_text(f"demo-monitor-fixture-{os.getpid()}")
    else:
        from google.auth.credentials import AnonymousCredentials
        from google.cloud import firestore
        from app.dependencies import get_export_job_repository
        from app.main import app
        from app.repositories.export_jobs import ExportJobRepository
        from app.settings import get_settings, Settings
        from e2e.local_iap import install_local_iap
        project = (args.state / "csv-project").read_text()
        if not project.startswith("demo-monitor-fixture-"):
            raise ValueError("expected local fixture project")
        settings = Settings(_env_file=None, monitor_allow_unverified_local=True,
                            monitor_admin_allowlist="admin@example.invalid,second@example.invalid")
        install_local_iap(app, settings)
        repo = ExportJobRepository(settings, client=firestore.Client(project=project, credentials=AnonymousCredentials()), files=files)
        app.dependency_overrides[get_export_job_repository] = lambda: repo
        app.dependency_overrides[get_settings] = lambda: settings
    if Path(sys.modules["app.main"].__file__).resolve().parents[1] != Path.cwd().resolve():
        raise ValueError("expected the Monitor application from the selected candidate or recovery runtime")
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ["MONITOR_LOCAL_PORT"]), access_log=False)


if __name__ == "__main__":
    main()
