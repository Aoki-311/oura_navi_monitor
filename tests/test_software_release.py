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
from test_routine_release import acceptance, release_proof, real_invariant_fixture
from test_monitor_data_contract_verifier import _Client


def test_writers_compile_in_strict_dry_run():
    import re

    class Queries:
        def __init__(self):
            self.statements = []
            self.reject_news_snapshot = False

        def query(self, sql, *, job_config, location):
            assert job_config.dry_run and not job_config.use_query_cache
            assert location == "US"
            names = [item["name"] for item in job_config.to_api_repr()["query"]["queryParameters"]]
            assert len(set(names)) == len(names)
            assert set(re.findall(r"(?<!@)@(\w+)", sql)) <= set(names)
            self.statements.append(sql)
            if self.reject_news_snapshot and sql.startswith("SELECT") and "email_verified_since" in sql:
                raise ValueError("missing News roster field")
            return SimpleNamespace(total_bytes_processed=100)

    client = Queries()
    settings = Settings(_env_file=None, **{key.lower(): value for key, value in release.news_usage_environment().items()})
    labels = [result["file"] for result in writer_dry_runs(client, settings)]
    assert labels == ["chat", "news", "chat_roster_insert", "chat_event_source", "news_roster_read", "dashboard_turn_read"]
    assert all("BEGIN TRANSACTION" in sql for sql in client.statements[:2])
    assert all("BEGIN TRANSACTION" not in sql and ";" not in sql for sql in client.statements[2:])
    assert "INSERT INTO" in client.statements[2] and "@user_scope_rows" in client.statements[2]
    assert "event.legacy_lcs_proven" in client.statements[3]
    assert "email_verified_since" in client.statements[4]
    assert "dashboard_turn_index" in client.statements[5]
    client.reject_news_snapshot = True
    with pytest.raises(ValueError, match="news_roster_read"):
        writer_dry_runs(client, settings)


@pytest.mark.parametrize("column,wrong_type", [("email_verified_since", "STRING"), ("roster_export_scope_json", "INT64"),
                                                ("hire_year", "STRING"), ("space_id", "BOOL"), ("persistence_evidence", "BOOL"),
                                                ("snapshot_scope_policy_version", "INT64")])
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


CSV_BUILD = "71566b51-4aad-41e5-ad6e-c8691829fdeb"


def rehearsed_csv(tmp_path, manifest, rollback):
    origin = "http://127.0.0.1:18080"
    data = {"verificationKind": "image-app-files-with-local-fixtures", "chromium": "CLI-rehearsal-fixture", "origin": origin, "expired": 410,
            "gitSha": manifest["gitSha"], "candidateImage": manifest["image"],
            "baseImage": rollback["baseImage"], "recoveryImage": rollback["image"], "records": []}
    for index, label in enumerate(("summary", "person", "legacy-inline", "legacy-object")):
        job_id = f"export_{index:040x}"
        for phase in ("candidate", "recovery"):
            path = tmp_path / f"{phase}-{label}.csv"
            data_by_label = {
                "legacy-inline": "セクション,項目,値\n個人サマリー,質問数,37\n",
                "legacy-object": "期間内質問数\n37\n",
            }
            path.write_text(data_by_label.get(label, f"kind,turns\n{label},2\n"))

        filename = {"legacy-inline": "monitor_user_2026-08-01_2026-08-01_JST.csv",
                    "legacy-object": "monitor_summary_all_2026-08-01_2026-08-01_JST.csv"}.get(label, label + ".csv")
        saved = {"filename": filename, "bytes": path.stat().st_size, "sha256": release.file_digest(path)}
        data["records"].append({"label": label, "sourceSha256": "a" * 64, "url": origin + f"/api/export/jobs/{job_id}/download",
                                "jobId": job_id, "rows": 1, **saved, "recovery": saved,
                                "foreignAdmin": 404, "unauthenticated": 401})
    path = tmp_path / "csv-rehearsal.json"
    path.write_text(json.dumps(data))
    return {"path": str(path), "sha256": release.file_digest(path)}


@pytest.mark.parametrize("corrupt", ["owner", "origin", "empty", "image", "source-only", "bytes", "artifact", "missing-person"])
def test_first_csv_gate_rechecks_same_origin_and_real_attachments(tmp_path, corrupt):
    manifest = {"gitSha": "a" * 40, "image": "candidate@sha256:" + "b"*64}
    rollback = {"image": "recovery@sha256:" + "c"*64, "baseImage": "legacy@sha256:" + "d"*64}
    path = Path(rehearsed_csv(tmp_path, manifest, rollback)["path"])
    release.validate_csv_rehearsal(path, manifest, rollback)
    evidence = json.loads(path.read_text())
    person = evidence["records"][1]
    if corrupt == "owner":
        person["foreignAdmin"] = 200
    elif corrupt == "origin":
        person["url"] = person["url"].replace("18080", "18081")
    elif corrupt == "source-only":
        evidence["verificationKind"] = "source-with-local-fixtures"
    elif corrupt == "empty":
        person["rows"] = 0
    elif corrupt == "image":
        evidence["recoveryImage"] = manifest["image"]
    elif corrupt == "bytes":
        person["recovery"]["bytes"] += 1
    elif corrupt == "artifact":
        (tmp_path / "recovery-summary.csv").write_bytes(b"another attachment")
    else:
        evidence["records"].pop()
    path.write_text(json.dumps(evidence))
    with pytest.raises(ValueError):
        release.validate_csv_rehearsal(path, manifest, rollback)


class Provider:
    """No roster client, IAP writer or general-purpose command executor is provided."""
    def __init__(self, manifest, live):
        self.m, self.live = manifest, live
        self.commands = []
        self.interrupt_create = True
        self.fs = object()

    def inventory(self):
        return copy.deepcopy(self.live)

    def rag_job(self):
        return self.live["ragJob"]

    def rag_activity(self, *, job_exists, rollback=False):
        assert job_exists is (self.live["ragJob"] is not None)
        work = copy.deepcopy(self.live["ragWork"])
        if rollback:
            work.update(openReplacements=[], pausedRuns=[], reservedResources=[])
        return work

    def permission_preflight(self):
        return {"checked": True, "fixture": True}

    def verify_writer_contract(self):
        return {"writerDryRuns": ["chat", "news"], "fixture": True}

    def validate_data(self, *, expected_scope_policy=release.SCOPE_POLICY_VERSION):
        pair = release.publication_pair(self.live["pipeline"], expected_scope_policy)
        return {"publishedRunId": pair["chatPublishedRunId"], "dataThrough": pair["chatDataThrough"],
                "newsUsage": {"publishedRunId": pair["newsPublishedRunId"], "dataThrough": pair["newsDataThrough"]},
                "scopePolicyVersion": expected_scope_policy, "fixture": True}

    def gcloud(self, *args):
        self.commands.append(list(args))
        verb = args[:3]
        if args[:2] == ("builds", "describe"):
            repo = self.m["image"].split("@")[0]
            images = [{"name": repo, "digest": self.m["image"].split("@")[1]}]
            steps = []
            if args[2] == CSV_BUILD and self.m.get("firstV2Upgrade"):
                images = [{"name": repo + "-csv-rollback:" + self.m["gitSha"], "digest": "sha256:" + "d" * 64}]
                steps = [{"id": "build-csv-recovery", "name": "gcr.io/cloud-builders/docker",
                          "args": ["build", "-f", "deploy/Dockerfile.csv-rollback", "-t", images[0]["name"], "."]}]
            return {"id": args[2], "steps": steps, "status": "SUCCESS",
                    "substitutions": {"COMMIT_SHA": self.m["gitSha"], "_CANDIDATE_BUILD_ID": self.m["buildId"]},
                    "sourceProvenance": {"resolvedGitSource": {"url": "https://github.com/Aoki-311/oura_navi_monitor.git", "revision": self.m["gitSha"]}},
                    "results": {"images": images}}
        if verb == ("run", "services", "describe"):
            return self.inventory()["service"]
        if verb == ("run", "services", "get-iam-policy"):
            return self.inventory()["iam"]
        if verb == ("run", "revisions", "describe"):
            return self.live["reviewedRevisions"][args[3]]
        if verb in {("scheduler", "jobs", "pause"), ("scheduler", "jobs", "resume")}:
            self.live["schedulers"][args[3]]["state"] = "ENABLED" if args[2] == "resume" else "PAUSED"
            if args[2] == "resume" and self.m.get("firstV2Upgrade"):
                for source, row in self.live["pipeline"].items():
                    row.update(scope_policy_version=release.SCOPE_POLICY_VERSION, published_run_id=source + "-run",
                               data_through="2026-11-28T03:04:12Z")
                self.live["pipeline"]["news_usage"]["roster_snapshot_run_id"] = "published-run"
                raise release.Pending("simulated lost resume response followed by a real schedule tick")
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
            destination = next(arg for arg in args if arg.startswith("--to-revisions=")).removeprefix("--to-revisions=").removesuffix("=100")
            candidate = next((arg.removeprefix("--update-tags=candidate=") for arg in args if arg.startswith("--update-tags=candidate=")), self.m["revision"])
            traffic = [{"tag": "candidate", "revisionName": candidate, "percent": 100 if candidate == destination else 0}]
            if destination != candidate:
                assert destination in self.live["reviewedRevisions"]
                traffic.append({"revisionName": destination, "percent": 100})
            self.live["service"]["spec"]["traffic"] = copy.deepcopy(traffic)
            self.live["service"]["status"]["traffic"] = [dict(traffic[0], url="https://candidate.example"), *copy.deepcopy(traffic[1:])]
        else:
            raise AssertionError(f"unexpected provider operation: {args}")
        return {}


@pytest.mark.parametrize(("existing", "first"), [(False, False), (True, False), (False, True)])
def test_software_cli_all_stages_with_no_personnel_writes(tmp_path, monkeypatch, existing, first):
    m, live, _ = real_invariant_fixture(tmp_path, monkeypatch)
    for key in ("expectedRoster", "workbook", "workbookSha256"):
        m.pop(key)
    (tmp_path / "roster.xlsx").unlink()
    m.update(protocol=release.SOFTWARE_PROTOCOL, ragJob=workloads.RAG_JOB,
             ragServiceAccount=workloads.RAG_ACCOUNT, projectNumber="643644246736",
             iapAudience="/projects/643644246736/global/backendServices/56789",
             exportBucket="private-monitor-test-export")
    service, revision = live["service"], live["revision"]
    if first:
        # Production shape from the 2026-11-28 read-only inventory, with offline Build/run IDs.
        writer = f"lcs-agent@{release.PROJECT}.iam.gserviceaccount.com"
        m.update(firstV2Upgrade=True, projectNumber="643644246736", webServiceAccount=writer,
                 jobServiceAccount=writer, iapAudience="/projects/643644246736/locations/us-central1/services/oura-navi-monitor",
                 previousRevision="oura-navi-monitor-6aa7864-c5e10435")
        m["schedulerAccounts"] = {release.SCHEDULER: f"oura-monitor-scheduler@{release.PROJECT}.iam.gserviceaccount.com",
                                  release.LEGACY_SCHEDULER: writer}
        for name, scheduler in live["schedulers"].items():
            scheduler["httpTarget"]["oauthToken"]["serviceAccountEmail"] = m["schedulerAccounts"][name]
        live["schedulers"][release.LEGACY_SCHEDULER]["schedule"] = "*/15 * * * *"
        for plane in ("status", "spec"):
            service[plane]["traffic"][0]["revisionName"] = m["previousRevision"]
        service["metadata"]["annotations"]["run.googleapis.com/iap-enabled"] = "true"
        service["metadata"]["annotations"]["run.googleapis.com/ingress"] = "all"
        service["metadata"]["annotations"]["run.googleapis.com/invoker-iam-disabled"] = "true"
        revision["spec"]["serviceAccountName"] = live["job"]["spec"]["serviceAccountName"] = writer
        for entry in live["job"]["spec"]["containers"][0]["env"]:
            if entry["name"] == "MONITOR_ANALYTICS_START_AT":
                entry["value"] = "2026-03-16T00:00:00Z"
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
    observed_base = m["image"].split("@")[0] + "@sha256:855db8af0574c679b3251978471fce53f2ee05b31ab96820a6dc210e4c0397ae"
    previous_refresh = m["image"].split("@")[0] + "@sha256:c42a1766d2525c62753dd146028e2f204ba830518f9adfd7d99de96b9b7d87e9"
    live["job"]["spec"]["containers"][0]["image"] = previous_refresh if first else "previous"
    if first:
        fallback, previous = copy.deepcopy(revision), copy.deepcopy(revision)
        fallback_name = f"{release.SERVICE}-fb-{m['gitSha'][:7]}-{m['buildId'][:8]}"
        for rev, name, img in ((fallback, fallback_name, m["image"].split("@")[0] + "-csv-rollback@sha256:" + "d"*64),
                               (previous, m["previousRevision"], observed_base)):
            rev["metadata"]["name"] = name
            rev["metadata"]["labels"]["serving.knative.dev/service"] = release.SERVICE
            rev["spec"]["containers"][0]["image"] = img
            rev["status"]["imageDigest"] = img
        env = fallback["spec"]["containers"][0]["env"]
        env[:] = [row for row in env if row["name"] != workloads.RAG_FENCE_ENV]
        fallback["metadata"]["labels"]["csv-rollback"] = "6aa7864"
        fallback["metadata"]["labels"]["csv-build-id"] = CSV_BUILD
        previous["metadata"]["labels"]["git-sha"] = "6aa78642a4ae453d4b263779d79bd35641373c46"
        live["reviewedRevisions"] = {fallback_name: fallback, m["previousRevision"]: previous, m["revision"]: revision}
    for source, row in live["pipeline"].items():
        row["data_through"] = "2026-11-28T02:01:34.828795Z" if source == "published" else "2026-11-28T02:03:13.936359Z"
        if first:
            row.update(scope_policy_version=release.PREVIOUS_SCOPE_POLICY_VERSION, published_run_id=source + "-v2")
    if first:
        live["pipeline"]["news_usage"]["roster_snapshot_run_id"] = "published-v2"
    live["legacyRagRevisions"] = [m["previousRevision"]] if existing else []
    live["unfencedRagRevisions"] = []
    live["ragWork"] = {"pendingCommands": False, "unfinishedExecutions": 0, "leasedLibraries": []}
    live["ragJob"] = document_job("previous") if existing else None
    live["iapBackend"] = {"id": "56789", "iapEnabled": True, "service": release.SERVICE, "region": release.REGION}
    live["schedulers"][release.SCHEDULER]["state"] = "ENABLED"
    from scripts import collect_legacy_pause_evidence as collector, monitor_legacy_dts as legacy
    cloud = Provider(m, live)
    cloud.credential = "isolated"
    monkeypatch.setattr(collector, "collect", lambda *a, **kw: release_proof(m, live, "2026-11-28T03:"))
    monkeypatch.setattr(legacy, "LEGACY_QUERY_SHA256", release.LEGACY_QUERY_SHA256)
    m["legacyTransferResource"] = legacy.TRANSFER
    live["legacyTransfer"].update(name=legacy.TRANSFER, disabled=True, updateTime="2026-11-28T02:00:00Z",
                                  displayName="oura_navi_monitor_aggregate_refresh", dataSourceId="scheduled_query",
                                  ownerInfo={"email": legacy.OWNER})
    dep = Path(m["legacyDependencyEvidence"])
    dep.write_text(json.dumps(release.load(dep) | {"transferResource": legacy.TRANSFER}))
    m["legacyDependencyEvidenceSha256"] = release.file_digest(dep)
    locks = []
    monkeypatch.setattr(release, "Cloud", lambda *_: cloud)
    monkeypatch.setattr(release, "verify_operator_source", lambda sha: None)
    monkeypatch.setattr(release, "own_locks", lambda *a, **kw: locks.append(kw))
    monkeypatch.setattr(release, "release_operation_lock", lambda *a: None)
    monkeypatch.setattr(release, "release_release_lock", lambda *a: None)
    monkeypatch.setattr(release, "now", lambda: "2026-11-28T03:00:00+00:00")
    manifest_path, state_path = tmp_path / "manifest.json", tmp_path / "routine-state.json"
    manifest_path.write_text(json.dumps(m))
    def cli(args):
        monkeypatch.setattr(sys, "argv", ["routine_release", *map(str,args), "--credential-file", "/fixture/no-credentials"])
        return release.main()
    assert cli(["plan", "--manifest", manifest_path, "--evidence-dir", tmp_path]) == 0
    evidence = tmp_path / "acceptance.json"
    receipt = acceptance(tmp_path, m, copy.deepcopy(live))
    if existing:
        receipt["legacyRagIntakePaused"] = True
    if first:
        receipt.update(chatPublishedRunId="published-v2", newsPublishedRunId="news_usage-v2")
        receipt["csvRollbackEvidence"] = rehearsed_csv(tmp_path, m, release.load(state_path)["csvRollbackReceipt"])
        baseline = tmp_path / "previous-stable-turn-count.json"
        baseline.write_text(json.dumps({"origin": live["service"]["status"]["url"], "revision": m["previousRevision"],
                                         "sampleIdHash": "b" * 64, "dateJst": "2026-11-20", "oldPublishedCount": 2,
                                         "chatPublishedRunId": "published-v2", "newsPublishedRunId": "news_usage-v2",
                                         "chatDataThrough": live["pipeline"]["published"]["data_through"]}))
    receipt["deniedRequests"] = {"ordinaryEmployee": 403, "unauthenticated": "google-sign-in"}
    denials = tmp_path / "local-denials.json"
    denials.write_text(json.dumps(receipt["deniedRequests"]))
    receipt["denialEvidence"] = {"path": str(denials), "sha256": release.file_digest(denials)}
    from datetime import datetime, timezone
    receipt["capturedAt"] = datetime.now(timezone.utc).isoformat()
    for stage in release.SOFTWARE_STAGES:
        state = release.load(state_path)
        args = ["step", "--state", state_path, "--stage", stage, "--apply", "--confirm", release.confirmation(state, stage)]
        if stage in {"freeze", "promote-reader", "update-job", "verify-readers"} or (first and stage == "complete"):
            receipt["stage"] = "candidate-software" if stage in {"freeze", "promote-reader"} else "production-software"
            if stage == "complete":
                receipt.update(stage="production-software-v3", chatPublishedRunId="published-run", newsPublishedRunId="news_usage-run")
            receipt["origin"] = "https://candidate.example" if receipt["stage"] == "candidate-software" else "https://production.example"
            if first:
                sample = {"sampleIdHash": "b"*64, "dateJst": "2026-11-20", "verifiedTurns": 2, "readerTurns": 2,
                          "oldPublishedCount": 2, "restoredTurns": 0, "removedRepeatAttempts": 0,
                          "chatDataThrough": live["pipeline"]["published"]["data_through"],
                          **{k: receipt[k] for k in ("origin", "revision", "chatPublishedRunId", "newsPublishedRunId")}}
                sample["oldReaderEvidence"] = {"path": str(baseline), "sha256": release.file_digest(baseline)}
                sample_file = tmp_path / (stage + "-turns.json")
                sample_file.write_text(json.dumps(sample))
                receipt["historicalTurnsEvidence"] = {"path": str(sample_file), "sha256": release.file_digest(sample_file)}
            evidence.write_text(json.dumps(receipt))
            args.extend(["--acceptance-receipt", evidence])
        if stage == "complete":
            natural = tmp_path / "natural.json"
            natural.write_text(json.dumps({"executionName": release.JOB + "-abcde"}))
            args.extend(["--natural-evidence", natural])
        if stage == "freeze" and first:
            # Retiring the old account constraint does not authorize enabling its schedule.
            legacy = live["schedulers"][release.LEGACY_SCHEDULER]
            legacy["state"] = "ENABLED"
            with pytest.raises(ValueError, match="must remain paused"):
                cli(args)
            legacy["state"] = "PAUSED"
            live["unfencedRagRevisions"] = ["unknown-tag"]
            with pytest.raises(release.Pending, match="retire old writable"):
                cli(args)
            assert not locks and release.load(state_path)["pendingStage"] is None
            assert live["schedulers"][release.SCHEDULER]["state"] == "ENABLED"
            live["unfencedRagRevisions"] = []
            live["ragWork"]["pendingCommands"] = True
            with pytest.raises(release.Pending, match="pendingCommands"):
                cli(args)
            assert not locks and release.load(state_path)["pendingStage"] is None
            assert live["schedulers"][release.SCHEDULER]["state"] == "ENABLED"
            live["ragWork"]["pendingCommands"] = False
        if stage == "restore-schedulers" and first:
            row = live["pipeline"]["news_usage"]
            actual = row["data_through"]
            row["data_through"] = "2026-11-28T02:05:00Z"
            with pytest.raises(ValueError, match="frozen publication changed"):
                cli(args)
            row["data_through"] = actual
            with pytest.raises(release.Pending, match="lost resume"):
                cli(args)
            assert release.load(state_path)["restoredAt"]
            args.append("--recover")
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
    if first:
        assert result["frozenPublication"]["policy"] == release.PREVIOUS_SCOPE_POLICY_VERSION
        assert result["dataReceipt"]["scopePolicyVersion"] == release.SCOPE_POLICY_VERSION
        assert result["historicalTurnComparison"]["readerTurns"] == 2
        assert [cmd[3] for cmd in cloud.commands if cmd[:3] == ["scheduler", "jobs", "resume"]] == [release.SCHEDULER]
        from scripts import csv_rollback
        def rollback_cli(action):
            monkeypatch.setattr(sys, "argv", ["csv_rollback", action, "--manifest", str(manifest_path),
                                               "--credential-file", "/fixture/no-credentials", "--evidence-dir", str(tmp_path)])
            csv_rollback.main()
        rollback_cli("target")
        target = result["csvRollbackReceipt"]["revision"]
        cloud.gcloud("run", "services", "update-traffic", release.SERVICE, f"--region={release.REGION}", f"--to-revisions={target}=100", f"--update-tags=candidate={target}")
        rollback_cli("verify-serving")
        assert release.allocation(live["service"]) == [{"revisionName": target, "percent": 100}]
        assert live["job"]["spec"]["containers"][0]["image"] == m["image"]
        assert live["schedulers"][release.LEGACY_SCHEDULER]["state"] == "PAUSED"
    assert result["completedStages"] == list(release.SOFTWARE_STAGES)
    assert result["ragJobReceipt"]["image"] == m["image"]
    assert locks and not any(cmd[:3] == ["run","jobs","execute"] for cmd in cloud.commands)
    if os.getenv("MONITOR_SOFTWARE_RELEASE_TRACE"):
        prefix = Path(os.environ["MONITOR_SOFTWARE_RELEASE_TRACE"])
        prefix.with_name(prefix.name + ("-first-v2.json" if first else "-update.json" if existing else "-create.json")).write_text(
            json.dumps({"provider": "offline fixtures", "baselinePolicy": result["baseline"]["pipeline"]["published"]["scope_policy_version"],
                        "frozen": result.get("frozenPublication"), "final": result["dataReceipt"],
                        "turnComparison": result.get("historicalTurnComparison"),
                        "baselineSchedulers": result["baseline"]["schedulers"], "manifest": m,
                        "csvRollback": result.get("csvRollbackReceipt"), "resumeAckLost": first,
                        "stableTrafficAfterRehearsal": release.allocation(live["service"]),
                        "trafficByPlaneAfterRehearsal": release.traffic_planes(live["service"], label=release.SERVICE),
                        "signedStages": sorted(result.get("acceptance", {})), "historicalCountsInThisControllerTraceAreFixtures": True,
                        "refreshImageAfterRehearsal": release.job_image(live["job"]),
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

def test_document_release_fence_checks_traffic_and_old_tagged_ingress(monkeypatch):
    from scripts import csv_rollback
    from scripts.csv_rollback import BASE_IMAGE, BASE_SHA
    target = BASE_IMAGE.split("@")[0] + "@sha256:" + "c" * 64
    previous = target.replace("c" * 64, "d" * 64)
    def revision(image, marker=None, git_sha=None):
        env = [{"name": workloads.RAG_FENCE_ENV, "value": marker}] if marker else []
        return {"metadata": {"labels": {"git-sha": git_sha}}, "spec": {"containers": [{"image": image, "env": env}]},
                "status": {"imageDigest": image}}

    cloud = object.__new__(release.Cloud)
    cloud.m = {"revision": "candidate", "image": target}
    candidate = revision(target, workloads.RAG_FENCE_VERSION)
    revisions = {
        "readonly": revision(BASE_IMAGE, git_sha=BASE_SHA), "no-fence": revision(previous),
        "v1": revision(previous, "service-lock-v1"), "previous-v2": revision(previous, "service-lock-v2"),
        "same-software": revision(target, "service-lock-v2"), "shifted-entry": revision(target, "service-lock-v2"),
    }
    revisions["shifted-entry"]["spec"]["containers"][0]["command"] = ["different"]
    def provider(*args):
        assert args[:3] == ("run", "revisions", "describe")
        return revisions[args[3]]
    cloud.gcloud = provider

    def inventory(traffic, desired=None):
        unprotected = []
        service = {"metadata": {"generation": 2}, "spec": {"traffic": traffic if desired is None else desired},
                   "status": {"traffic": traffic, "observedGeneration": 2}}
        remaining = cloud.legacy_rag_revisions(service, candidate, unfenced=unprotected)
        return remaining, unprotected

    tagged = [{"revisionName": "candidate", "tag": "candidate"}, {"revisionName": "readonly", "tag": "old"}]
    assert inventory([*tagged, {"revisionName": "readonly", "percent": 100}]) == ([], [])
    assert inventory([*tagged, {"revisionName": "previous-v2", "percent": 100}]) == (["previous-v2"], [])
    assert inventory([*tagged, {"revisionName": "candidate", "percent": 100}, {"revisionName": "same-software", "tag": "current"}]) == ([], [])
    aliases = [{"revisionName": name, "tag": name} for name in ("v1", "previous-v2", "no-fence", "shifted-entry")]
    assert inventory([*tagged, *aliases]) == (["no-fence", "previous-v2", "shifted-entry", "v1"], ["no-fence", "shifted-entry"])
    assert inventory(tagged, [*tagged, {"revisionName": "v1", "tag": "pending-tag"}]) == (["v1"], [])
    # Normal v3 upgrade from an earlier CSV rollback: use its original Build, not this candidate.
    old_recovery = workloads.SERVICE + "-fb-89abcde-01234567"
    revisions[old_recovery] = revision(previous)
    checked = []
    def verified(provider, manifest, row):
        checked.append(row)
        assert manifest is cloud.m and not manifest.get("firstV2Upgrade")
        return {"image": previous}
    monkeypatch.setattr(csv_rollback, "verify_readonly_ingress", verified)
    assert inventory([*tagged, {"revisionName": old_recovery, "percent": 100}]) == ([], [])
    assert checked == [revisions[old_recovery]]
    monkeypatch.setattr(csv_rollback, "verify_readonly_ingress", lambda *args: {"image": target})
    assert inventory([*tagged, {"revisionName": old_recovery, "percent": 100}]) == ([old_recovery], [old_recovery])
    with pytest.raises(ValueError, match="revision"):
        inventory([{"tag": "unknown"}])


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

@pytest.mark.parametrize("drift", ["mismatched-news", "other-scope", "zero-turns", "previously-missing", "unsourced-count", "other-run", "stale-watermark"])
def test_first_upgrade_rejects_mismatched_snapshot_or_unreconciled_turns(drift):
    pair = {
        "published": {"status": "succeeded", "published_run_id": "chat", "scope_policy_version": release.PREVIOUS_SCOPE_POLICY_VERSION,
                      "data_through": "2026-11-28T02:01:34.828795Z"},
        "news_usage": {"status": "succeeded", "published_run_id": "news", "scope_policy_version": release.PREVIOUS_SCOPE_POLICY_VERSION,
                       "data_through": "2026-11-28T02:03:13.936359Z", "roster_snapshot_run_id": "chat"},
    }
    if drift == "mismatched-news":
        pair["news_usage"]["roster_snapshot_run_id"] = "old"
    if drift == "other-scope":
        pair["news_usage"]["scope_policy_version"] = release.SCOPE_POLICY_VERSION
    if drift in {"mismatched-news", "other-scope"}:
        with pytest.raises(ValueError):
            release.publication_pair(pair, release.PREVIOUS_SCOPE_POLICY_VERSION)
        return
    snapshot = release.publication_pair(pair, release.PREVIOUS_SCOPE_POLICY_VERSION)
    receipt = {"origin": "https://candidate.example", "revision": "candidate", "chatPublishedRunId": "chat", "newsPublishedRunId": "news"}
    sample = {**receipt, "dateJst": "2026-11-20", "sampleIdHash": "b" * 64, "readerTurns": 2, "verifiedTurns": 2,
              "oldPublishedCount": 1, "restoredTurns": 1, "removedRepeatAttempts": 0, "chatDataThrough": snapshot["chatDataThrough"]}
    assert release.validate_old_turns(sample, receipt, snapshot)["readerTurns"] == 2
    sample.update({"zero-turns": {"readerTurns": 0, "verifiedTurns": 0, "oldPublishedCount": 0, "restoredTurns": 0},
                   "previously-missing": {"oldPublishedCount": 0, "restoredTurns": 2},
                   "unsourced-count": {"readerTurns": 3}, "other-run": {"newsPublishedRunId": "other"},
                   "stale-watermark": {"chatDataThrough": "2026-11-20T00:00:00Z"}}[drift])
    with pytest.raises(ValueError):
        release.validate_old_turns(sample, receipt, snapshot)
