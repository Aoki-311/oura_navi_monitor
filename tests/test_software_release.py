"""Run the operator CLI with isolated provider responses; record every mutation."""
import copy
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from app.settings import Settings
from scripts import routine_release as release
from scripts import release_workloads as workloads
from scripts.dry_run_monitor_sql import writer_dry_runs
from scripts.verify_monitor_data_contract import verify_storage_contract
from test_routine_release import acceptance, proof, real_invariant_fixture
from test_monitor_data_contract_verifier import _Client


def test_writers_compile_in_strict_dry_run():
    class Queries:
        def __init__(self):
            self.names = []

        def query(self, sql, *, job_config, location):
            import re
            assert job_config.dry_run is True and job_config.use_query_cache is False
            assert location == "US" and "BEGIN TRANSACTION" in sql and "MERGE " in sql
            names = [item["name"] for item in job_config.to_api_repr()["query"]["queryParameters"]]
            assert len(set(names)) == len(names)
            assert set(re.findall(r"(?<!@)@(\w+)", sql)) <= set(names)
            self.names.append("news" if "news_usage_events" in sql else "chat")
            return SimpleNamespace(total_bytes_processed=100)
    client = Queries()
    settings = Settings(_env_file=None, **{key.lower(): value for key, value in release.news_usage_environment().items()})
    assert [result["file"] for result in writer_dry_runs(client, settings)] == ["chat", "news"]
    assert client.names == ["chat", "news"]


@pytest.mark.parametrize("column,wrong_type", [("email_verified_since", "STRING"), ("roster_export_scope_json", "INT64"),
                                                ("hire_year", "STRING"), ("space_id", "BOOL"), ("persistence_evidence", "BOOL")])
def test_preflight_rejects_wrong_field_types(column, wrong_type):
    client = _Client()
    get = client.get_table
    def drift(name):
        table = get(name)
        for field in table.schema:
            if field.name == column:
                field.field_type = wrong_type
        return table
    client.get_table = drift
    with pytest.raises(ValueError, match=column + " type mismatch"):
        verify_storage_contract(client, "project.dataset", include_news=False)


def document_job(image):
    return {"metadata": {"name": workloads.RAG_JOB, "generation": "1"},
            "status": {"observedGeneration": "1", "conditions": [{"type": "Ready", "status": "True"}]},
            "spec": {"serviceAccountName": workloads.RAG_ACCOUNT, "taskCount": 1, "parallelism": 1,
                     "timeoutSeconds": 600, "maxRetries": 1, "containers": [{"image": image,
                     "command": ["python"], "args": ["-m", "app.jobs.rag_versions"],
                     "env": [{"name": key, "value": value} for key, value in workloads.RAG_ENV.items()]}]}}


@pytest.mark.parametrize("field", ["identity", "command", "image", "env", "ready"])
def test_rag_readback_rejects_mismatches(field):
    job = document_job("target")
    if field == "identity":
        job["spec"]["serviceAccountName"] = "writer"
    elif field == "ready":
        job["status"]["observedGeneration"] = "0"
    elif field == "command":
        job["spec"]["containers"][0]["args"] = []
    elif field == "env":
        job["spec"]["containers"][0]["env"][0]["value"] = "wrong"
    else:
        job["spec"]["containers"][0]["image"] = "old"
    with pytest.raises(ValueError):
        workloads.verify_rag_job(job, "target")


class Provider:
    """No roster client, IAP writer or general-purpose command executor is provided."""
    def __init__(self, manifest, live):
        self.m, self.live = manifest, live
        self.commands = []
        self.interrupt_create = True
        self.fs = object()

    def inventory(self):
        return copy.deepcopy(self.live)

    def rag_activity(self, *, job_exists):
        assert job_exists is (self.live["ragJob"] is not None)
        return copy.deepcopy(self.live["ragWork"])

    def permission_preflight(self):
        return {"checked": True, "fixture": True}

    def verify_writer_contract(self):
        return {"writerDryRuns": ["chat", "news"], "fixture": True}

    def validate_data(self):
        return {"checked": True, "fixture": True}

    def execution_proof(self, name, start, *, natural):
        assert natural
        receipt = proof(self.m, self.live)
        return json.loads(json.dumps(receipt).replace("2026-11-17T00:", "2026-11-17T01:"))

    def gcloud(self, *args):
        self.commands.append(list(args))
        verb = args[:3]
        if args[:2] == ("builds", "describe"):
            return {"status": "SUCCESS", "substitutions": {"COMMIT_SHA": self.m["gitSha"]},
                    "sourceProvenance": {"resolvedGitSource": {"url": "https://github.com/Aoki-311/oura_navi_monitor.git", "revision": self.m["gitSha"]}},
                    "results": {"images": [{"name": self.m["image"].split("@")[0], "digest": self.m["image"].split("@")[1]}]}}
        if verb in {("scheduler", "jobs", "pause"), ("scheduler", "jobs", "resume")}:
            self.live["schedulers"][args[3]]["state"] = "ENABLED" if args[2] == "resume" else "PAUSED"
        elif verb in {("run", "jobs", "create"), ("run", "jobs", "update")} and args[3] == workloads.RAG_JOB:
            assert args == workloads.rag_deploy_arguments(self.live["ragJob"] is None, self.m["image"])
            self.live["ragJob"] = document_job(self.m["image"])
            if args[2] == "create" and self.interrupt_create:
                self.interrupt_create = False
                raise release.Pending("simulated lost create response")
        elif verb == ("run", "jobs", "update") and args[3] == release.JOB:
            self.live["job"]["spec"]["containers"][0]["image"] = self.m["image"]
        elif verb == ("run", "services", "update-traffic") and args[3] == release.SERVICE:
            self.live["legacyRagRevisions"] = []
            traffic = [{"tag": "candidate", "revisionName": self.m["revision"], "percent": 100}]
            self.live["service"]["spec"]["traffic"] = copy.deepcopy(traffic)
            self.live["service"]["status"]["traffic"] = [dict(traffic[0], url="https://candidate.example")]
        else:
            raise AssertionError(f"unexpected provider operation: {args}")
        return {}


@pytest.mark.parametrize("existing", [False, True])
def test_software_cli_all_stages_with_no_personnel_writes(tmp_path, monkeypatch, existing):
    m, live, _ = real_invariant_fixture(tmp_path, monkeypatch)
    for key in ("expectedRoster", "workbook", "workbookSha256"):
        m.pop(key)
    (tmp_path / "roster.xlsx").unlink()
    m.update(protocol=release.SOFTWARE_PROTOCOL, ragJob=workloads.RAG_JOB,
             ragServiceAccount=workloads.RAG_ACCOUNT, iapAudience="/projects/12345/global/backendServices/56789",
             exportBucket="private-monitor-test-export")
    service, revision = live["service"], live["revision"]
    for resource, name in ((service, release.SERVICE), (revision, m["revision"])):
        resource["metadata"].update(name=name, namespace=m["projectNumber"])
        resource["metadata"].setdefault("labels", {})["cloud.googleapis.com/location"] = release.REGION
    service["status"]["traffic"][1]["url"] = "https://candidate.example"
    service["status"]["url"] = "https://production.example"
    web_env = {"MONITOR_IAP_AUDIENCE": m["iapAudience"], "MONITOR_EXPORT_BUCKET": m["exportBucket"],
               "MONITOR_ALLOW_UNVERIFIED_LOCAL": "false", "MONITOR_ADMIN_ALLOWLIST": "admin@example.com",
               **release.news_usage_environment()}
    web_env[workloads.RAG_FENCE_ENV] = workloads.RAG_FENCE_VERSION
    revision["spec"]["containers"][0]["env"] = [{"name": k, "value": v} for k, v in web_env.items()]
    live["job"]["spec"]["containers"][0]["image"] = "previous"
    live["legacyRagRevisions"] = ["fixture-old-web"] if existing else []
    live["ragWork"] = {"pendingCommands": False, "unfinishedExecutions": 0, "leasedLibraries": []}
    live["ragJob"] = document_job("previous") if existing else None
    live["iapBackend"] = {"id": "56789", "iapEnabled": True, "service": release.SERVICE, "region": release.REGION}
    live["schedulers"][release.SCHEDULER]["state"] = "ENABLED"
    cloud = Provider(m, live)
    locks = []
    monkeypatch.setattr(release, "Cloud", lambda *_: cloud)
    monkeypatch.setattr(release, "verify_operator_source", lambda sha: None)
    monkeypatch.setattr(release, "own_locks", lambda *a, **kw: locks.append(kw))
    monkeypatch.setattr(release, "release_operation_lock", lambda *a: None)
    monkeypatch.setattr(release, "release_release_lock", lambda *a: None)
    monkeypatch.setattr(release, "now", lambda: "2026-11-17T01:00:00+00:00")
    manifest_path, state_path = tmp_path / "manifest.json", tmp_path / "routine-state.json"
    manifest_path.write_text(json.dumps(m))
    def cli(args):
        monkeypatch.setattr(sys, "argv", ["routine_release", *map(str,args), "--credential-file", "/fixture/no-credentials"])
        return release.main()
    assert cli(["plan", "--manifest", manifest_path, "--evidence-dir", tmp_path]) == 0
    evidence = tmp_path / "acceptance.json"
    receipt = acceptance(tmp_path, m, live)
    if existing:
        receipt["legacyRagIntakePaused"] = True
    receipt["deniedRequests"] = {"ordinaryEmployee": 403, "unauthenticated": "google-sign-in"}
    denials = tmp_path / "local-denials.json"
    denials.write_text(json.dumps(receipt["deniedRequests"]))
    receipt["denialEvidence"] = {"path": str(denials), "sha256": release.file_digest(denials)}
    live["pipeline"]["published"]["scope_policy_version"] = "summary_department_v3"
    from datetime import datetime, timezone
    receipt["capturedAt"] = datetime.now(timezone.utc).isoformat()
    for stage in release.SOFTWARE_STAGES:
        state = release.load(state_path)
        args = ["step", "--state", state_path, "--stage", stage, "--apply", "--confirm", release.confirmation(state, stage)]
        if stage in {"freeze", "promote-reader", "update-job", "verify-readers"}:
            receipt["stage"] = "candidate-software" if stage in {"freeze", "promote-reader"} else "production-software"
            receipt["origin"] = "https://candidate.example" if receipt["stage"] == "candidate-software" else "https://production.example"
            evidence.write_text(json.dumps(receipt))
            args.extend(["--acceptance-receipt", evidence])
        if stage == "complete":
            natural = tmp_path / "natural.json"
            natural.write_text(json.dumps({"executionName": release.JOB + "-abcde"}))
            args.extend(["--natural-evidence", natural])
        if stage == "freeze" and existing:
            # A claimed command can outlive its dispatch; pause and wait without touching the Job.
            live["ragWork"]["pendingCommands"] = True
            with pytest.raises(release.Pending, match="pendingCommands"):
                cli(args)
            assert release.load(state_path)["pendingStage"] == "freeze"
            live["ragWork"]["pendingCommands"] = False
            args.append("--recover")
        if stage == "update-rag-job" and existing:
            # A late queued execution can be visible even after the command terminal receipt.
            live["ragWork"]["unfinishedExecutions"] = 1
            mutations_before = list(cloud.commands)
            with pytest.raises(release.Pending, match="unfinishedExecutions"):
                cli(args)
            assert cloud.commands == mutations_before
            live["ragWork"]["unfinishedExecutions"] = 0
        if stage == "complete" and existing:
            live["legacyRagRevisions"] = ["old-pinned-tag"]
            with pytest.raises(release.Pending, match="old-pinned-tag"):
                cli(args)
            live["legacyRagRevisions"] = []
            args.append("--recover")
        if stage == "update-rag-job" and not existing:
            with pytest.raises(release.Pending):
                cli(args)
            assert release.load(state_path)["pendingStage"] == stage
            args.append("--recover")
        assert cli(args) == 0
    assert sum(command[:3] == ["run", "jobs", "create"] for command in cloud.commands) == int(not existing)
    result = release.load(state_path)
    assert result["completedStages"] == list(release.SOFTWARE_STAGES)
    assert result["ragJobReceipt"]["image"] == m["image"]
    assert locks and not any(cmd[:3] == ["run","jobs","execute"] for cmd in cloud.commands)
    if os.getenv("MONITOR_SOFTWARE_RELEASE_TRACE"):
        prefix = Path(os.environ["MONITOR_SOFTWARE_RELEASE_TRACE"])
        prefix.with_name(prefix.name + ("-update.json" if existing else "-create.json")).write_text(
            json.dumps({"provider": "offline fixtures", "baselinePolicy": "summary_department_v3",
                        "stages": result["completedStages"], "commands": cloud.commands,
                        "rosterClientAccesses": 0, "iapMutations": 0, "ragJobReceipt": result["ragJobReceipt"],
                        "finalDocumentDrain": result["finalRagDrain"],
                        "queuedCommandAndUnfinishedExecutionBlocked": existing}, indent=2))


def test_default_cli_refuses_single_use_roster_manifest_before_cloud_access(tmp_path, monkeypatch):
    from test_routine_release import manifest
    m = tmp_path / "migration.json"
    m.write_text(json.dumps(manifest(tmp_path)))
    monkeypatch.setattr(sys, "argv", ["routine_release", "plan", "--manifest", str(m), "--evidence-dir", str(tmp_path),
                                     "--credential-file", "/fixture/no-credentials"])
    monkeypatch.setattr(release, "Cloud", lambda *_: pytest.fail("release should stop before provider access"))
    with pytest.raises(ValueError, match="different workflow"):
        release.main()


def test_document_preflight_reads_every_store_without_draining_commands(monkeypatch):
    from app.jobs import rag_versions as job
    from app.repositories import rag_versions as repositories
    from app.domain.rag_versions import LIBRARIES

    class Response:
        text = workloads.RAG_ACCOUNT

        def raise_for_status(self):
            pass

        def json(self):
            return {"permissions": ["run.jobs.run"]}

    class Session:
        def get(self, url, **kwargs):
            assert url.startswith("https://example.invalid/") and kwargs["params"]["pageSize"] == 1
            return Response()

        def post(self, url, **kwargs):
            assert url.endswith(":testIamPermissions") and kwargs["json"] == {"permissions": ["run.jobs.run"]}
            return Response()

    visited = []
    def library(entry):
        return SimpleNamespace(verify_reader=lambda: visited.append(entry.id), http=Session(),
                               base="https://example.invalid/", docs=entry.id)
    monkeypatch.setattr(repositories, "VertexLibrary", library)
    monkeypatch.setattr(repositories, "VersionJournal", lambda: SimpleNamespace(current=lambda key: None))
    monkeypatch.setattr(job, "Commands", lambda: pytest.fail("preflight must never acquire or run the queue"))
    monkeypatch.setattr(job.requests, "get", lambda *a, **k: Response())
    monkeypatch.setenv("CLOUD_RUN_JOB", workloads.RAG_JOB)
    job.main(["--preflight"])
    assert set(visited) == set(LIBRARIES) and len(visited) == 4

@pytest.mark.parametrize("native,public,disabled,restricted,valid", [
    (True, False, True, False, True), (False, False, True, False, False),
    (False, False, False, True, True), (False, True, False, True, False),
    (False, False, True, True, False), (False, False, False, False, False),
])
def test_absolute_ingress_contract(native, public, disabled, restricted, valid):
    service = {"metadata": {"annotations": {"run.googleapis.com/iap-enabled": str(native).lower(),
               "run.googleapis.com/ingress": "internal-and-cloud-load-balancing" if restricted else "all",
               "run.googleapis.com/invoker-iam-disabled": str(disabled).lower()}}}
    policy = {"bindings": [{"members": ["allUsers" if public else "serviceAccount:authorized"]}]}
    audience = "/projects/123/locations/us-central1/services/oura-navi-monitor" if native else "/projects/123/global/backendServices/467"
    backend = {"id": "467", "iapEnabled": True, "service": release.SERVICE, "region": release.REGION}
    if valid:
        workloads.verify_ingress(service, policy, audience, backend)
    else:
        with pytest.raises(ValueError):
            workloads.verify_ingress(service, policy, audience, backend)

@pytest.mark.parametrize("blocked", ["pendingCommands", "unfinishedExecutions", "leasedLibraries",
                                     "openReplacements", "pausedRuns", "reservedResources"])
def test_unfinished_document_work_blocks_old_image_rollback(blocked):
    activity = dict(pendingCommands=False, unfinishedExecutions=0, leasedLibraries=[],
                    openReplacements=[], pausedRuns=[], reservedResources=[])
    release.require_idle_rag(activity, rollback=True)
    activity[blocked] = True
    with pytest.raises(release.Pending, match=blocked):
        release.require_idle_rag(activity, rollback=True)
    if blocked in {"openReplacements", "pausedRuns", "reservedResources"}:
        release.require_idle_rag(activity)


def test_document_drain_checks_four_live_slots_all_command_owners_and_unstarted_executions():
    from datetime import datetime, timedelta, timezone
    from app.domain.rag_versions import LIBRARIES
    libraries = list(LIBRARIES)
    class Ref:
        def __init__(self, *parts):
            self.parts = parts
        def collection(self, key):
            return Ref(*self.parts, key)
        document = collection
        def get(self, *, field_paths):
            assert field_paths == ["leaseUntil", "token", "job.stage"]
            library = self.parts[1]
            data = {"job": {"stage": "restored"}}
            if library == libraries[0]:
                data.update(job={"stage": "verify_old"}, leaseUntil=datetime.now(timezone.utc) + timedelta(minutes=3))
            return SimpleNamespace(to_dict=lambda: data)
        def select(self, fields):
            assert fields == []
            return self
        def limit(self, n):
            assert n == 1
            return self
        def where(self, *, filter):
            assert (filter.field_path, filter.op_string, filter.value) == ("state", "in", ["queued", "running"])
            return self
        def stream(self):
            present = self.parts == ("monitor_rag_commands",) or (
                self.parts[1] == libraries[1] and self.parts[-1] in {"paused", "reserved_resources"})
            return iter([object()] if present else [])
    cloud = object.__new__(release.Cloud)
    cloud.fs = Ref()
    def provider(*args):
        assert args == ("run", "jobs", "executions", "list", f"--job={release.RAG_JOB}", f"--region={release.REGION}")
        return [{"status": {"completionTime": "done"}}] * 101 + [{"status": {"runningCount": 1}}, {"status": {}}]
    cloud.gcloud = provider
    no_job = cloud.rag_activity(job_exists=False, rollback=True)
    assert no_job["pendingCommands"] and no_job["leasedLibraries"] == [libraries[0]]
    assert no_job["unfinishedExecutions"] == 0
    assert cloud.rag_activity(job_exists=True, rollback=True) == {
        "pendingCommands": True, "unfinishedExecutions": 2, "leasedLibraries": [libraries[0]],
        "openReplacements": [libraries[0]], "pausedRuns": [libraries[1]], "reservedResources": [libraries[1]],
    }

def test_document_release_fence_checks_traffic_and_old_tagged_ingress():
    entry = {"name": workloads.RAG_FENCE_ENV, "value": workloads.RAG_FENCE_VERSION}
    def revision(env):
        return {"spec": {"containers": [{"env": env}]}}
    stable, previous = revision([entry]), revision([])
    cloud = object.__new__(release.Cloud)
    cloud.m = {"revision": "candidate"}
    def provider(*args):
        assert args[:3] == ("run", "revisions", "describe")
        return {"stable": stable, "previous": previous}[args[3]]
    cloud.gcloud = provider
    service = {"status": {"traffic": [{"revisionName": "stable", "percent": 100},
                                       {"revisionName": "candidate", "tag": "candidate"},
                                       {"revisionName": "previous", "tag": "other"}]}}
    assert cloud.legacy_rag_revisions(service, revision([entry])) == ["previous"]
    service["status"]["traffic"].pop()
    assert not cloud.legacy_rag_revisions(service, revision([entry]))
    service["status"]["traffic"].append({"tag": "unknown"})
    with pytest.raises(ValueError, match="revision"):
        cloud.legacy_rag_revisions(service, revision([entry]))

@pytest.mark.parametrize("disposition,accepted", [("aborted_pre", True), ("authorized_post_recovery", False)])
def test_routine_freeze_reuses_only_an_aborted_prior_intent_tombstone(disposition, accepted, tmp_path, monkeypatch):
    from test_routine_release import inventory, manifest, state_for
    m = manifest(tmp_path)
    state = state_for(m, inventory(m), "freeze")
    service, _ = release.identities(state)
    retired = {**release._expected_lock(service), "lockState": "retired", "disposition": disposition,
               "releasedAt": "fixture", "intentPayloadSha256": "a" * 64, "staticContractSha256": "b" * 64}
    records = {release.service_lock_document_id(service): retired}
    acquired = []
    class FS:
        def collection(self, name):
            return self
        def document(self, key):
            return SimpleNamespace(get=lambda: SimpleNamespace(exists=key in records, to_dict=lambda: records[key]))
    cloud = SimpleNamespace(fs=FS())
    monkeypatch.setattr(release, "acquire_release_lock", lambda fs, identity: acquired.append("service"))
    monkeypatch.setattr(release, "acquire_operation_lock", lambda fs, identity: acquired.append("refresh"))
    if accepted:
        release.own_locks(cloud, state, acquire=True)
        assert acquired == ["service", "refresh"]
    else:
        with pytest.raises(ValueError, match="different intent"):
            release.own_locks(cloud, state, acquire=True)
        assert not acquired
