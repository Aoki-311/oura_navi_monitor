"""Download on the candidate, restart the legacy web runtime, then reuse the original links."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.csv_rollback import BASE_IMAGE, BASE_SHA, REPOSITORY, ROLLBACK_REPOSITORY


def stage_source(destination):
    with subprocess.Popen(["git", "archive", BASE_SHA, "app", "frontend", "sql", "requirements.txt"],
                          cwd=ROOT, stdout=subprocess.PIPE) as archive:
        with tarfile.open(fileobj=archive.stdout, mode="r|*") as source:
            source.extractall(destination, filter="data")
        if archive.wait():
            raise ValueError("could not extract the legacy Monitor")
    for line in (ROOT / "deploy/Dockerfile.csv-rollback").read_text().splitlines():
        if line.startswith("COPY "):
            _, *sources, target = line.split()
            if target.startswith("/tmp/"):
                continue
            for name in sources:
                shutil.copyfile(ROOT / name, destination / target / Path(name).name)
    subprocess.run(["patch", "-f", "-F", "0", "-p0", "-i", str(ROOT / "deploy/legacy-web-privacy.patch")],
                   cwd=destination, check=True, stdout=subprocess.DEVNULL)
    subprocess.run([sys.executable, "-B", ROOT / "scripts/adapt_legacy_csv.py", destination], check=True)


def extract_image(repository, image, destination):
    if not re.fullmatch(re.escape(repository) + r"@sha256:[0-9a-f]{64}", image):
        raise ValueError("expected an immutable image from the Monitor repository")
    metadata = json.loads(subprocess.check_output(["docker", "image", "inspect", image]))[0]
    if image not in metadata["RepoDigests"]:
        raise ValueError("the local image digest does not match the approved artifact")
    container = subprocess.check_output(["docker", "create", "--pull=never", image], text=True).strip()
    try:
        subprocess.run(["docker", "cp", container + ":/app/.", str(destination)], check=True)
    finally:
        subprocess.run(["docker", "rm", container], check=True, stdout=subprocess.DEVNULL)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scratch", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--startup-timeout", type=int, default=400, metavar="SECONDS",
                        help="Maximum wall time for each local fixture to become ready (default 400 seconds)")
    parser.add_argument("--manifest", type=Path, help="Exact candidate manifest for a local immutable-image rehearsal")
    parser.add_argument("--recovery-image", help="Verified recovery artifact digest, already available in local Docker")
    args = parser.parse_args()
    if args.startup_timeout <= 0:
        parser.error("--startup-timeout must be positive")
    args.output = args.output.resolve()
    args.scratch = args.scratch.resolve()
    if bool(args.manifest) != bool(args.recovery_image):
        parser.error("image rehearsal requires --manifest and --recovery-image together")
    if not re.fullmatch(r"127\.0\.0\.1:[1-9][0-9]*", os.environ.get("FIRESTORE_EMULATOR_HOST", "")):
        parser.error("start a disposable Firestore emulator on loopback first")
    if args.output.exists() and any(args.output.iterdir()):
        parser.error("--output must be a fresh evidence directory")
    if os.environ.get("K_SERVICE"):
        parser.error("use isolated local web processes")
    origin = f"http://127.0.0.1:{args.port}"
    args.output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="csv-rehearsal-", dir=args.scratch) as directory:
        work = Path(directory).resolve()
        candidate = ROOT
        recovery = work / "recovery"
        recovery.mkdir()
        binding = {"verificationKind": "source-with-local-fixtures", "baseImage": BASE_IMAGE}
        if args.manifest:
            from scripts.routine_release import manifest_contract, verify_operator_source
            manifest = manifest_contract(json.loads(args.manifest.read_text()))
            verify_operator_source(manifest["gitSha"])
            candidate = work / "candidate"
            candidate.mkdir()
            extract_image(REPOSITORY, manifest["image"], candidate)
            extract_image(ROLLBACK_REPOSITORY, args.recovery_image, recovery)
            binding.update(verificationKind="image-app-files-with-local-fixtures", gitSha=manifest["gitSha"],
                           candidateImage=manifest["image"], recoveryImage=args.recovery_image)
        else:
            stage_source(recovery)
        env = {**os.environ, "TMPDIR": str(work), "PYTHONDONTWRITEBYTECODE": "1",
               "MONITOR_LOCAL_PORT": str(args.port), "MONITOR_LOCAL_BULK_CSV": "1",
               "GOOGLE_APPLICATION_CREDENTIALS": str(work / "no-cloud-credentials"),
               "CLOUDSDK_CONFIG": str(work / "no-cloud-configuration"), "NO_PROXY": "127.0.0.1,localhost",
               "HTTP_PROXY": "http://127.0.0.1:9", "HTTPS_PROXY": "http://127.0.0.1:9", "ALL_PROXY": "http://127.0.0.1:9"}

        @contextmanager
        def serve(mode, runtime):
            variables = {**env, "PYTHONPATH": os.pathsep.join(map(str, (runtime, ROOT, ROOT / "tests")))}
            with (args.output / (mode + "-service.log")).open("w") as log:
                proc = subprocess.Popen([sys.executable, "-B", ROOT / "e2e/csv_rollback_fixture.py", mode, work],
                                        cwd=runtime, env=variables, stdout=log, stderr=log)
                try:
                    deadline = time.monotonic() + args.startup_timeout
                    while time.monotonic() < deadline:
                        if proc.poll() is not None:
                            raise RuntimeError(f"{mode} web fixture failed; inspect its log")
                        try:
                            if mode == "storage":
                                if (work / "csv-media-url").exists():
                                    break
                            else:
                                with urlopen(origin + "/openapi.json", timeout=2):
                                    break
                        except OSError:
                            pass
                        time.sleep(1)
                    else:
                        raise TimeoutError(f"{mode} fixture did not become ready")
                    yield
                finally:
                    proc.terminate()
                    try:
                        proc.wait(timeout=30)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()

        with serve("storage", candidate):
            for mode, runtime in (("candidate", candidate), ("recovery", recovery)):
                with serve(mode, runtime):
                    subprocess.run(["node", ROOT / "e2e/csv-rollback-browser-check.cjs", mode, origin, args.output,
                                    (work / "csv-project").read_text(), work / "csv-legacy-snapshots.json"], cwd=ROOT, env=env, check=True, timeout=720)
        path = args.output / "rollback.json"
        path.write_text(json.dumps(json.loads(path.read_text()) | binding, indent=2) + "\n")


if __name__ == "__main__":
    main()
