import re
import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.render_runtime_env import news_usage_environment, render_refresh_env


def test_candidate_browser_mounts_native_download_dashboard():
    import posixpath
    root = Path(__file__).resolve().parents[1]
    build = (root / "cloudbuild.yaml").read_text().split("id: candidate-browser-contract", 1)[1].split("  - id:", 1)[0]
    mounts = {source: (target, mode) for source, target, mode in
              re.findall(r"-v /workspace/([a-z0-9]+):([^ :]+)(:ro)?", build)}
    working_dir = re.search(r"-w ([^ ]+)", build).group(1)
    assert working_dir == mounts["e2e"][0]
    fixture = (root / "e2e/tests/export-download-server.js").read_text()
    relative = re.search(r'path.resolve\(__dirname, "([^"]+)"\)', fixture).group(1)
    assets = posixpath.normpath(posixpath.join(working_dir, "tests", relative))
    assert mounts["frontend"] == (assets, ":ro")
    assert (root / "frontend/index.html").is_file()


def test_release_configuration_removes_the_legacy_identity_secret_binding() -> None:
    root = Path(__file__).resolve().parents[1]
    cloudbuild = (root / "cloudbuild.yaml").read_text(encoding="utf-8")
    runtime_files = "\n".join(
        (root / relative).read_text(encoding="utf-8")
        for relative in ("deploy/cloudrun.env.yaml", "scripts/bootstrap_gcp.sh")
    )
    assert "MONITOR_IDENTITY_HMAC_KEY" not in runtime_files
    assert "oura-navi-monitor-identity-hmac" not in cloudbuild
    assert "--set-secrets" not in cloudbuild
    assert "--remove-secrets=MONITOR_IDENTITY_HMAC_KEY" in cloudbuild
    policy = (root / "app" / "refresh_policy.py").read_text(encoding="utf-8")
    assert 'scheduler_cron: str = "5 * * * *"' in policy
    assert "max_window_hours: int = 24" in policy
    assert "MONITOR_REFRESH_MAX_WINDOW_HOURS" not in runtime_files


def test_cloud_build_gates_the_candidate_with_browser_contract_and_immutable_digest() -> None:
    root = Path(__file__).resolve().parents[1]
    cloudbuild = (root / "cloudbuild.yaml").read_text(encoding="utf-8")
    dockerignore = (root / ".dockerignore").read_text(encoding="utf-8")
    gcloudignore = (root / ".gcloudignore").read_text(encoding="utf-8")

    assert "candidate-browser-contract" in cloudbuild
    assert "mcr.microsoft.com/playwright:v1.58.2-noble" in cloudbuild
    assert "npm ci --no-audit --no-fund && npm test" in cloudbuild
    assert "scripts/extract_docker_push_digest.sh" in cloudbuild
    assert "image_summary.digest" not in cloudbuild
    assert "gcloud artifacts docker images describe" not in cloudbuild
    assert "@$$\u007bdigest}" in cloudbuild
    assert "--no-traffic" in cloudbuild
    pipeline = " ".join(cloudbuild.replace("\\\n", " ").split())
    job_apply = 'release_material_registration_job.py deploy --apply --cloud-build --image "$${immutable_image}"'
    job_readback = 'release_material_registration_job.py verify --cloud-build --image "$${immutable_image}"'
    assert pipeline.index(job_apply) < pipeline.index('gcloud run deploy "${_SERVICE_NAME}"') < pipeline.index(job_readback)
    assert cloudbuild.count('--registration-mode "$$RELEASE_REGISTRATION_MODE"') == 4
    assert cloudbuild.count('--material-image "$${immutable_image}"') == 2
    assert cloudbuild.count('"RELEASE_REGISTRATION_MODE=${_MATERIAL_REGISTRATION_MODE}"') == 3
    assert "_MATERIAL_REGISTRATION_MODE: upload-and-register" in cloudbuild
    prepare_mutations = pipeline.index("release_material_mutation_job.py deploy ")
    verify_mutations = pipeline.index("release_material_mutation_job.py verify ")
    deploy_web = pipeline.index('gcloud run deploy "${_SERVICE_NAME}"')
    assert prepare_mutations < deploy_web < verify_mutations
    assert cloudbuild.count('--mutation-job "$${mutation_job}"') == 2
    assert '--pin-output /workspace/monitor-mutation-job.txt' in pipeline
    assert 'verify --cloud-build --image "$${immutable_image}" --job-name "$${mutation_job}"' in pipeline

    assert "--no-allow-unauthenticated" not in cloudbuild
    assert "scripts/verify_candidate_readback.py" in cloudbuild
    assert "scripts/verify_service_access_contract.py" not in cloudbuild
    assert "--revision-suffix" in cloudbuild
    assert "monitor-candidate-revision.txt" in cloudbuild
    assert "monitor-predeploy-runtime-service-account.txt" in cloudbuild
    assert "current Monitor runtime service account does not match" in cloudbuild
    assert "scripts/verify_candidate_service.py" not in cloudbuild
    assert "--candidate-tag candidate" in cloudbuild
    assert '--expected-project-id "${PROJECT_ID}"' in cloudbuild
    assert '--expected-project-number "${PROJECT_NUMBER}"' in cloudbuild
    assert '--expected-region "${_REGION}"' in cloudbuild
    assert "--max-attempts 30" in cloudbuild
    assert "--poll-seconds 2" in cloudbuild
    assert 'build_id="${BUILD_ID}"' in cloudbuild
    assert cloudbuild.count('--project "${PROJECT_ID}"') == cloudbuild.count(
        "gcloud run"
    )
    assert cloudbuild.count('--region "${_REGION}"') == cloudbuild.count("gcloud run")
    assert "latestCreatedRevisionName" not in cloudbuild
    assert dockerignore.startswith("*\n")
    for allowed in ("!Dockerfile", "!requirements.txt", "!app/**", "!frontend/**", "!sql/**"):
        assert allowed in dockerignore
    for build_only in ("!cloudbuild.yaml", "!requirements-dev.txt", "!deploy/**", "!scripts/**", "!tests/**", "!e2e/**"):
        assert build_only not in dockerignore
    assert gcloudignore.startswith("*\n")
    for required_upload in (
        "!cloudbuild.yaml",
        "!requirements-dev.txt",
        "!deploy/**",
        "!scripts/**",
        "!tests/**",
        "!e2e/**",
        "!.dockerignore",
    ):
        assert required_upload in gcloudignore
    assert "**/credentials/**" in gcloudignore
    assert "**/*service-account*.json" in gcloudignore
    assert "e2e/node_modules/**" in gcloudignore
    credential_wrapper = root / "scripts" / "credential_shell.sh"
    readback_owner = (root / "scripts" / "verify_candidate_readback.py").read_text(
        encoding="utf-8"
    )
    assert credential_wrapper.is_file()
    assert "!scripts/**" in gcloudignore
    assert not credential_wrapper.name.endswith(".json")
    assert re.search(r'"services",\s*"describe"', readback_owner)
    assert re.search(r'"revisions",\s*"describe"', readback_owner)
    assert '"get-iam-policy"' in readback_owner
    assert "verify_access(" in readback_owner
    assert "verify_candidate(" in readback_owner
    assert "ReconciliationPending" in readback_owner


def test_cloud_build_checks_the_sdk_python_before_deploy_and_reuses_it_for_verification() -> None:
    root = Path(__file__).resolve().parents[1]
    cloudbuild = (root / "cloudbuild.yaml").read_text(encoding="utf-8")
    deploy = cloudbuild.split("  - id: cloud-run-deploy\n", 1)[1].split("  - id: verify-candidate\n", 1)[0]
    verify = cloudbuild.split("  - id: verify-candidate\n", 1)[1].split("\nsubstitutions:", 1)[0]
    invocation = "bash scripts/cloud_sdk_python.sh scripts/verify_candidate_readback.py"
    preflight = invocation + " --help >/dev/null"

    assert deploy.index(preflight) < deploy.index("gcloud run")
    assert invocation + " \\\n" in verify
    assert "python3 scripts/verify_candidate_readback.py" not in cloudbuild
    assert "apt-get" not in deploy + verify
    assert (root / "scripts/cloud_sdk_python.sh").is_file()


@pytest.mark.skipif(os.name == "nt", reason="POSIX bash script test (runs on Linux Cloud Build)")
def test_docker_push_receipt_extracts_one_exact_commit_digest(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    script = root / "scripts" / "extract_docker_push_digest.sh"
    commit_sha = "a" * 40
    digest = "sha256:" + "b" * 64
    push_log = tmp_path / "push.log"
    push_log.write_text(
        f"layer: pushed\n{commit_sha}: digest: {digest} size: 2414\n",
        encoding="utf-8",
    )

    result = subprocess.run(
        ["bash", str(script), commit_sha, str(push_log)],
        check=True,
        capture_output=True,
        text=True,
    )

    assert result.stdout.strip() == digest


@pytest.mark.skipif(os.name == "nt", reason="POSIX bash script test (runs on Linux Cloud Build)")
def test_docker_push_receipt_rejects_missing_or_duplicate_digest(
    tmp_path: Path,
) -> None:
    root = Path(__file__).resolve().parents[1]
    script = root / "scripts" / "extract_docker_push_digest.sh"
    commit_sha = "a" * 40
    digest = "sha256:" + "b" * 64
    push_log = tmp_path / "push.log"

    for text in (
        "push completed without a digest\n",
        f"{commit_sha}: digest: {digest} size: 1\n"
        f"{commit_sha}: digest: {digest} size: 1\n",
    ):
        push_log.write_text(text, encoding="utf-8")
        result = subprocess.run(
            ["bash", str(script), commit_sha, str(push_log)],
            check=False,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 2


def test_trigger_preserves_the_existing_monitor_runtime_contract() -> None:
    root = Path(__file__).resolve().parents[1]
    cloudbuild = (root / "cloudbuild.yaml").read_text(encoding="utf-8")
    trigger = (root / "scripts" / "create_github_trigger.sh").read_text(
        encoding="utf-8"
    )

    assert 'BUILD_SERVICE_ACCOUNT_EMAIL="${SERVICE_ACCOUNT##*/}"' in trigger
    assert '--service-account="${SERVICE_ACCOUNT}"' in trigger
    assert 'BRANCH_PATTERN="^main$"' in trigger
    assert '--build-config="cloudbuild.yaml"' in trigger
    assert "--require-approval" in trigger
    assert "cloudbuild.app.yaml" not in trigger
    assert "_WEB_RUNTIME_SERVICE_ACCOUNT" not in trigger
    assert "required-web-reader@invalid.invalid" not in cloudbuild
    assert (
        "_RUNTIME_SERVICE_ACCOUNT: "
        "lcs-agent@lcs-developer-483404.iam.gserviceaccount.com"
    ) in cloudbuild


def test_refresh_activation_separates_writer_from_scheduler_invoker() -> None:
    root = Path(__file__).resolve().parents[1]
    bootstrap = (root / "scripts" / "bootstrap_gcp.sh").read_text(encoding="utf-8")

    assert "--web-runtime-service-account" not in bootstrap
    assert "refresh writer and scheduler invoker identities must be distinct" in bootstrap


def test_refresh_env_replaces_the_single_analytics_start_owner(tmp_path: Path) -> None:
    source = tmp_path / "base.yaml"
    output = tmp_path / "refresh.yaml"
    source.write_text(
        'MONITOR_PROJECT_ID: "project"\n'
        'MONITOR_BQ_DATASET: "dataset"\n'
        'MONITOR_BQ_LOCATION: "US"\n'
        'MONITOR_SOURCE_SERVICE: "service"\n'
        'MONITOR_NEWS_USAGE_SOURCE_SERVICE: "news-source"\n'
        'MONITOR_NEWS_USAGE_START_AT: "2026-09-06T14:37:25.339Z"\n'
        'MONITOR_ANALYTICS_START_AT: ""\n',
        encoding="utf-8",
    )

    render_refresh_env(
        source=source,
        output=output,
        analytics_start_at="2026-08-24T00:00:00Z",
        project_id="runtime-project",
        dataset_id="runtime_dataset",
        location="EU",
        source_service="runtime-service",
    )

    text = output.read_text(encoding="utf-8")
    assert text.count("MONITOR_ANALYTICS_START_AT:") == 1
    assert 'MONITOR_ANALYTICS_START_AT: "2026-08-24T00:00:00Z"' in text
    assert 'MONITOR_PROJECT_ID: "runtime-project"' in text
    assert text.splitlines().count('MONITOR_QUERY_MAXIMUM_BYTES: "1610612736"') == 1
    assert news_usage_environment(output) == {
        "MONITOR_NEWS_USAGE_SOURCE_SERVICE": "news-source",
        "MONITOR_NEWS_USAGE_START_AT": "2026-09-06T14:37:25.339Z",
    }


def test_production_web_and_rebuilt_job_render_separate_query_caps(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    source = root / "deploy/cloudrun.env.yaml"
    web = tmp_path / "web.yaml"
    job = tmp_path / "job.yaml"
    subprocess.run(
        [sys.executable, str(root / "scripts/release_workloads.py"),
         "--project-number", "12345", "--audience", "/projects/12345/global/backendServices/67890",
         "--bucket", "test-monitor-exports", "--source", str(source), "--output", str(web),
         "--iap-worker-image", "us-central1-docker.pkg.dev/lcs-developer-483404/cloud-run-source-deploy/oura-navi-monitor@sha256:" + "a" * 64],
        check=True,
    )
    render_refresh_env(
        source=source, output=job, analytics_start_at="2026-03-16T00:00:00Z",
        project_id="lcs-developer-483404", dataset_id="oura_navi_monitor",
        location="US", source_service="lcs-rag-app",
    )
    pattern = r'^MONITOR_QUERY_MAXIMUM_BYTES: "(\d+)"$'
    assert re.findall(pattern, web.read_text(), re.MULTILINE) == ["1073741824"]
    assert re.findall(pattern, job.read_text(), re.MULTILINE) == ["1610612736"]


@pytest.mark.parametrize("contents, message", [
    ('MONITOR_NEWS_USAGE_SOURCE_SERVICE: "lcs-rag-app"\n', "requires both"),
    ('MONITOR_NEWS_USAGE_START_AT: "2026-09-06T14:37:25.339Z"\n', "requires both"),
    ('MONITOR_NEWS_USAGE_SOURCE_SERVICE: "a"\nMONITOR_NEWS_USAGE_SOURCE_SERVICE: "b"\n', "one source owner"),
])
def test_news_release_rejects_partial_or_ambiguous_configuration(tmp_path, contents, message):
    source = tmp_path / "env.yaml"
    source.write_text(contents)
    with pytest.raises(ValueError, match=message):
        news_usage_environment(source)


def test_unconfigured_news_release_has_no_enabled_expectation(tmp_path):
    source = tmp_path / "env.yaml"
    source.write_text('MONITOR_PROJECT_ID: "project"\n')
    assert news_usage_environment(source) == {}


@pytest.mark.skipif(os.name == "nt", reason="POSIX bash script test (runs on Linux Cloud Build)")
def test_news_only_install_uses_canonical_sql_without_base_bootstrap(tmp_path):
    root = Path(__file__).resolve().parents[1]
    credential = tmp_path / "approved.json"
    credential.write_text("{}")
    credential.chmod(0o600)
    binary_dir = tmp_path / "bin"
    binary_dir.mkdir()
    bq = binary_dir / "bq"
    bq.write_text('#!/bin/sh\ncat >> "$CAPTURED_SQL"\n')
    bq.chmod(0o755)
    captured = tmp_path / "captured.sql"
    environment = {
        **os.environ, "PATH": f"{binary_dir}:{os.environ['PATH']}",
        "CAPTURED_SQL": str(captured),
    }
    environment.pop("CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE", None)
    environment.pop("GOOGLE_APPLICATION_CREDENTIALS", None)
    result = subprocess.run([
        "bash", str(root / "scripts/bootstrap_monitor_data.sh"),
        "--project", "test-project", "--dataset", "monitor_test",
        "--location", "US", "--python", sys.executable,
        "--credential-file", str(credential), "--news-usage-only", "--apply",
    ], env=environment, text=True, capture_output=True)
    assert result.returncode == 0, result.stderr
    sql = captured.read_text()
    assert "test-project.monitor_test.news_usage_events" in sql
    assert "test-project.monitor_test.news_usage_event_source" in sql
    assert "test-project.monitor_test.monitor_event_source" in sql
    assert "!= 'news_usage'" in sql
    assert "CREATE SCHEMA" not in sql
    assert "CREATE TABLE IF NOT EXISTS `test-project.monitor_test.question_events`" not in sql
    assert "${" not in sql


@pytest.mark.parametrize("value", ["", "2026-08-24", "2026-08-24T00:00:00+00:00"])
def test_refresh_env_rejects_an_unfrozen_or_inexact_start(
    tmp_path: Path,
    value: str,
) -> None:
    source = tmp_path / "base.yaml"
    source.write_text(
        'MONITOR_PROJECT_ID: "project"\n'
        'MONITOR_BQ_DATASET: "dataset"\n'
        'MONITOR_BQ_LOCATION: "US"\n'
        'MONITOR_SOURCE_SERVICE: "service"\n'
        'MONITOR_ANALYTICS_START_AT: ""\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="exact UTC analytics start"):
        render_refresh_env(
            source=source,
            output=tmp_path / "refresh.yaml",
            analytics_start_at=value,
            project_id="project",
            dataset_id="dataset",
            location="US",
            source_service="service",
        )


def test_job_and_web_use_identical_production_source_inventory():
    from scripts.render_runtime_env import verify_chat_source_environment
    # Missing optional bindings match the established single-source defaults.
    verify_chat_source_environment([])
    for key, value in [("MONITOR_MISW_SOURCE_EVIDENCE", "an-old-receipt"),
                       ("MONITOR_FIRESTORE_DATABASE", "other"), ("MONITOR_FIRESTORE_CHAT_COLLECTION", "other")]:
        with pytest.raises(ValueError, match=key):
            verify_chat_source_environment([dict(name=key, value=value)])
