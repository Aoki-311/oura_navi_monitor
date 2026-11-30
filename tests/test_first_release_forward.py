"""Exercise the personnel-independent first-release CLI with provider-shaped readbacks."""
import json
import sys
from functools import cached_property
from types import SimpleNamespace

import pytest
from google.auth.transport import requests as google_requests

from scripts import routine_release as release
from scripts.verify_monitor_data_contract import (
    NEWS_USAGE_VIEWS, READ_FACT_VIEWS, REQUIRED_API_ROUTINES, REQUIRED_SOURCE_VIEWS,
    SOURCE_COLUMNS, declared_column_types,
)
from test_software_release import setup_software_rehearsal


# Capture the real adapter before the fixture replaces credential and network access.
CloudReader = release.Cloud


class OfflineBigQuery:
    """Schema readbacks and dry-run replies only; executing a writer is a test failure."""

    missing_column = None

    @cached_property
    def columns(self):
        return declared_column_types()

    def get_table(self, reference):
        name = reference.rsplit(".", 1)[-1]
        is_view = name in REQUIRED_SOURCE_VIEWS or name in NEWS_USAGE_VIEWS
        if is_view and name not in READ_FACT_VIEWS:
            columns = SOURCE_COLUMNS.get(name, {})
        else:
            columns = self.columns[READ_FACT_VIEWS.get(name, name)]
        fields = [
            SimpleNamespace(name=col, field_type=typ.removeprefix("ARRAY<").removesuffix(">"),
                            mode="REPEATED" if typ.startswith("ARRAY<") else "NULLABLE")
            for col, typ in columns.items() if col != self.missing_column
        ]
        return SimpleNamespace(table_type="VIEW" if is_view else "TABLE", schema=fields)

    def get_routine(self, reference):
        assert reference.rsplit(".", 1)[-1] in REQUIRED_API_ROUTINES
        return SimpleNamespace(type_="TABLE_VALUED_FUNCTION")

    def query(self, sql, *, job_config, location):
        assert sql and location == "US" and job_config.dry_run and not job_config.use_query_cache
        return SimpleNamespace(total_bytes_processed=0)


@pytest.fixture
def first_plan(tmp_path, monkeypatch):
    manifest, live, cloud, locks, manifest_path, state_path = setup_software_rehearsal(
        tmp_path, monkeypatch, existing=False, first=True
    )
    assert manifest["exportBucket"] == "oura-navi-monitor-user_data"
    reads = []
    reader = object.__new__(CloudReader)
    reader.m = manifest
    reader.credential = str(tmp_path / "offline-operator.json")
    reader.bq = OfflineBigQuery()
    cloud.verify_writer_contract = reader.verify_writer_contract
    reader.credentials = SimpleNamespace(service_account_email=manifest["actor"])
    denied_permissions = set()

    def iam_post(url, *, json, timeout):
        assert url.endswith(":testIamPermissions") and timeout > 0
        granted = set(json["permissions"]) - denied_permissions
        return SimpleNamespace(status_code=200, json=lambda: {"permissions": sorted(granted)})

    monkeypatch.setattr(google_requests, "AuthorizedSession", lambda _: SimpleNamespace(post=iam_post))
    cloud.permission_preflight = reader.permission_preflight
    reader.rag_activity = cloud.rag_activity
    reader.dependency_definitions = lambda: live["dependencyDefinitions"]
    reader.query = lambda sql: (
        list(live["pipeline"].values()) if "pipeline_state" in sql else live["writers"]
    )

    def bq_read(argv):
        assert argv == ["bq", f"--project_id={release.PROJECT}", "--location=US", "show",
                        "--transfer_config", "--format=prettyjson", manifest["legacyTransferResource"]]
        return live["legacyTransfer"]

    reader.command = bq_read
    # The existing production web reader has no document-writing routes. No other
    # revision or image is available at this boundary except the new candidate.
    old_reader = live["reviewedRevisions"][manifest["previousRevision"]]

    def gcloud_read(*args):
        reads.append(args)
        if args[:3] == ("scheduler", "jobs", "list"):
            return list(live["schedulers"].values())
        if args[:3] == ("run", "jobs", "list"):
            return []  # First installation of the materials Job.
        if args[:4] == ("run", "jobs", "executions", "list"):
            return live["executions"]
        return {
            ("run", "services", "describe", release.SERVICE): live["service"],
            ("run", "services", "get-iam-policy", release.SERVICE): live["iam"],
            ("run", "jobs", "describe", release.JOB): live["job"],
            ("run", "revisions", "describe", manifest["revision"]): live["revision"],
            ("run", "revisions", "describe", manifest["previousRevision"]): old_reader,
        }[args[:4]]

    reader.gcloud = gcloud_read
    cloud.inventory = reader.inventory
    build = cloud.gcloud("builds", "describe", manifest["buildId"], f"--region={release.REGION}")
    cloud.commands.clear()

    def build_read(*args):
        if args[:2] != ("builds", "describe"):
            return gcloud_read(*args)
        assert args == ("builds", "describe", manifest["buildId"], f"--region={release.REGION}")
        reads.append(args)
        return build

    cloud.gcloud = build_read

    def plan():
        manifest_path.write_text(json.dumps(manifest))
        monkeypatch.setattr(sys, "argv", ["routine_release", "plan", "--manifest", str(manifest_path),
                            "--evidence-dir", str(tmp_path), "--credential-file", "/fixture/no-credentials"])
        return release.main()

    return SimpleNamespace(plan=plan, live=live, manifest=manifest, reader=reader, build=build, old_reader=old_reader,
                           locks=locks, state_path=state_path, reads=reads, denied_permissions=denied_permissions)


def test_plan_reads_only_the_candidate_build_and_routable_revisions(first_plan):
    run = first_plan
    assert run.plan() == 0
    state = release.load(run.state_path)
    assert "csvRollbackReceipt" not in state
    assert state["completedStages"] == []
    assert [probe["file"] for probe in state["writerContract"]["writerDryRuns"]] == [
        "chat", "news", "chat_roster_insert", "chat_event_source", "news_roster_read", "dashboard_turn_read"
    ]
    assert {"run.jobs.create", "iam.serviceAccounts.actAs"} <= set(state["permissionPreflight"]["permissions"])
    assert not run.locks
    assert [r[2] for r in run.reads if r[:2] == ("builds", "describe")] == [run.manifest["buildId"]]
    checked = {r[3] for r in run.reads if r[:3] == ("run", "revisions", "describe")}
    assert checked == {run.manifest["revision"], run.manifest["previousRevision"]}


@pytest.mark.parametrize("drift", ["", "digest", "sha", "source", "bucket", "entrypoint"])
def test_first_upgrade_with_forward_reader_already_serving_v2(first_plan, drift):
    from copy import deepcopy
    from scripts import release_workloads as workloads

    run = first_plan
    previous = run.manifest["previousRevision"]
    run.manifest["previousRevision"] = workloads.TRANSITION_READER_REVISION
    for plane in ("spec", "status"):
        for route in run.live["service"][plane]["traffic"]:
            if route.get("revisionName") == previous:
                route["revisionName"] = workloads.TRANSITION_READER_REVISION
    reader = run.old_reader
    reader["metadata"]["name"] = workloads.TRANSITION_READER_REVISION
    reader["metadata"]["labels"]["git-sha"] = workloads.TRANSITION_READER_SHA
    container = reader["spec"]["containers"][0]
    container["image"] = workloads.TRANSITION_READER_IMAGE
    reader["status"]["imageDigest"] = workloads.TRANSITION_READER_IMAGE
    env = {entry["name"]: deepcopy(entry) for entry in run.live["revision"]["spec"]["containers"][0]["env"]}
    for key, value in {"MONITOR_PROJECT_ID": release.PROJECT, "MONITOR_BQ_DATASET": release.DATASET,
                       "MONITOR_SOURCE_SERVICE": "lcs-rag-app", "MONITOR_FIRESTORE_DATABASE": "lcs-user-data"}.items():
        env[key] = {"name": key, "value": value}
    container["env"] = list(env.values())
    if drift == "digest":
        reader["status"]["imageDigest"] = workloads.REPOSITORY + "@sha256:" + "f" * 64
    elif drift == "sha":
        reader["metadata"]["labels"]["git-sha"] = "0" * 40
    elif drift == "source":
        env["MONITOR_SOURCE_SERVICE"]["value"] = "oura-navi-test"
    elif drift == "bucket":
        env["MONITOR_EXPORT_BUCKET"]["value"] = "another-bucket"
    elif drift == "entrypoint":
        container["command"] = ["changed"]
    if drift:
        with pytest.raises(ValueError):
            run.plan()
    else:
        assert run.plan() == 0
        state = release.load(run.state_path)
        assert state["baseline"]["pipeline"]["published"]["scope_policy_version"] == release.PREVIOUS_SCOPE_POLICY_VERSION
        assert not run.locks


@pytest.mark.parametrize("source,path,bad_value,reason", [
    ("manifest", ("project",), "wrong-project", "unsupported manifest project"),
    ("manifest", ("image",), "repo/image:latest", "exact Monitor image digest"),
    ("manifest", ("ragServiceAccount",), "other@lcs-developer-483404.iam.gserviceaccount.com", "document Job identity"),
    ("build", ("id",), "12345678-1234-1234-1234-123456789abd", "Build"),
    ("build", ("sourceProvenance", "resolvedGitSource", "revision"), "c" * 40, "Build resolved source"),
    ("build", ("results", "images", 0, "digest"), "sha256:" + "c" * 64, "Build result"),
    ("live", ("revision", "spec", "containers", 0, "image"), "different-image", "image digest"),
    ("live", ("service", "metadata", "namespace"), "98765", "project evidence"),
    ("live", ("revision", "spec", "serviceAccountName"), "other-web", "revision service account"),
    ("old_reader", ("spec", "serviceAccountName"), "other-runtime", "previous production reader runtime identity"),
    ("live", ("job", "spec", "serviceAccountName"), "other-writer", "refresh Job service account"),
    ("live", ("service", "metadata", "annotations", "run.googleapis.com/iap-enabled"), "false", "IAP must be enabled"),
    ("manifest", ("exportBucket",), "misw_rag_source", "private export bucket"),
    ("live", ("pipeline", "published", "status"), "running", "successful Chat and News"),
    ("live", ("pipeline", "news_usage", "roster_snapshot_run_id"), "earlier-chat", "current Chat roster"),
    ("live", ("schedulers", release.SCHEDULER, "state"), "PAUSED", "canonical Scheduler"),
    ("live", ("schedulers", release.LEGACY_SCHEDULER, "state"), "ENABLED", "paused legacy trigger"),
    ("live", ("schedulers", release.SCHEDULER, "schedule"), "*/5 * * * *", "Scheduler cadence"),
    ("live", ("schedulers", release.SCHEDULER, "httpTarget", "oauthToken", "serviceAccountEmail"),
     "other-scheduler", "Scheduler invoker identity"),
    ("live", ("legacyTransfer", "disabled"), False, "DTS must remain disabled"),
], ids=["wrong-project", "mutable-image", "wrong-materials-account", "wrong-build-id",
        "wrong-source-sha", "wrong-built-digest", "wrong-deployed-image", "wrong-live-project",
        "wrong-web-account", "wrong-previous-web-account", "wrong-refresh-account", "iap-off", "source-bucket-as-export",
        "chat-unpublished", "news-from-another-chat", "canonical-schedule-paused",
        "legacy-schedule-running", "wrong-schedule", "wrong-scheduler-account", "legacy-dts-enabled"])
def test_first_plan_refuses_drift_before_freezing(first_plan, source, path, bad_value, reason):
    resource = getattr(first_plan, source)
    for key in path[:-1]:
        resource = resource[key]
    resource[path[-1]] = bad_value
    with pytest.raises(ValueError, match=reason):
        first_plan.plan()
    assert not first_plan.state_path.exists()
    assert not first_plan.locks


def test_v2_cannot_bypass_first_install_checks_by_omitting_the_flag(first_plan):
    first_plan.manifest.pop("firstV2Upgrade")
    with pytest.raises(ValueError, match="successful Chat and News publications under summary_department_v3"):
        first_plan.plan()
    assert not first_plan.state_path.exists()


def test_first_plan_refuses_incomplete_statistics_schema(first_plan):
    first_plan.reader.bq.missing_column = "hire_year"
    with pytest.raises(ValueError, match="missing required columns: hire_year"):
        first_plan.plan()
    assert not first_plan.state_path.exists()
    assert not first_plan.locks


@pytest.mark.parametrize("denied", ["run.jobs.create", "iam.serviceAccounts.actAs"])
def test_first_plan_refuses_missing_release_permissions(first_plan, denied):
    first_plan.denied_permissions.add(denied)
    with pytest.raises(ValueError, match="required routine release permissions missing"):
        first_plan.plan()
    assert not first_plan.state_path.exists()
    assert not first_plan.locks


def test_first_plan_requires_approved_bucket_even_if_web_matches(first_plan):
    wrong = "oura-navi-monitor-other-export"
    first_plan.manifest["exportBucket"] = wrong
    web_env = first_plan.live["revision"]["spec"]["containers"][0]["env"]
    next(row for row in web_env if row["name"] == "MONITOR_EXPORT_BUCKET")["value"] = wrong
    with pytest.raises(ValueError, match="bucket"):
        first_plan.plan()
    assert not first_plan.state_path.exists()
    assert not first_plan.locks
