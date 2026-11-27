from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from app.jobs.rebuild_history import (
    HistoryRebuildJob,
    HistoryRows,
    TelemetryIndex,
    compile_conversation_history,
    parse_telemetry_line,
)
from app.jobs.project_firestore import (
    ChatConversationRecord,
    ChatRootRecord,
    FullChatSnapshot,
)


def _messages(*, error: bool = False) -> list[dict]:
    return [
        {
            "id": "user-message",
            "role": "user",
            "timestamp": "2026-08-20T01:00:00Z",
            "turnId": "turn-1",
            "modeAtSend": "internal",
            "attachmentFileIds": ["attachment-1"],
            "content": "this content must never be projected",
        },
        {
            "id": "assistant-message",
            "role": "assistant",
            "timestamp": "2026-08-20T01:00:30Z",
            "turnId": "turn-1",
            "traceId": "trace-1",
            "requestId": "request-1",
            "status": "failed" if error else "done",
            "errorMessage": "generation failed" if error else "",
            "content": "this answer must never be projected",
        },
    ]


def test_telemetry_line_parser_rejects_malformed_and_indexes_join_keys() -> None:
    assert parse_telemetry_line("INFO no event") is None
    assert parse_telemetry_line("stream_terminal_json {bad") is None
    records = [
        parse_telemetry_line(
            'request_user_metric_json {"trace_id":"trace-1","device_class":"mobile"}',
            source_ts=datetime(2026, 8, 20, tzinfo=timezone.utc),
        ),
        parse_telemetry_line(
        'stream_terminal_json={"trace_id":"trace-1","request_id":"request-1","terminal_event":"final","latency_ms":30000}',
            source_ts=datetime(2026, 8, 20, 0, 1, tzinfo=timezone.utc),
        ),
    ]
    index = TelemetryIndex.from_records(item for item in records if item is not None)
    assert index.requests_by_trace["trace-1"]["device_class"] == "mobile"
    assert index.terminal("request-1", "trace-1")["terminal_event"] == "final"


def test_history_compiler_uses_runtime_truth_for_comparable_complete_delivery() -> None:
    telemetry = TelemetryIndex.from_records(
        [
            {
                "family": "request_user_metric_json",
                "payload": {"trace_id": "trace-1", "device_class": "desktop"},
                "source_ts": datetime(2026, 8, 20, tzinfo=timezone.utc),
            },
            {
                "family": "stream_terminal_json",
                "payload": {
                    "trace_id": "trace-1",
                    "request_id": "request-1",
                    "terminal_event": "final",
                    "latency_ms": 30000,
                    "revision_name": "lcs-rag-app-00241-hoh",
                    "git_sha": "ffca2d3",
                },
                "source_ts": datetime(2026, 8, 20, 0, 1, tzinfo=timezone.utc),
            },
            {
                "family": "tmcs_stage_latency_json",
                "payload": {
                    "trace_id": "trace-1",
                    "request_id": "request-1",
                    "status": "completed",
                    "demand_delivery_state_counts": {"delivered": 2, "partial": 0, "omitted": 0},
                    "demand_system_fault_counts": {},
                    "writer_error_code": "",
                    "stage_latency_ms": {"request_spec": 4000},
                },
                "source_ts": datetime(2026, 8, 20, 0, 1, 1, tzinfo=timezone.utc),
            },
        ]
    )

    questions, answers = compile_conversation_history(
        roster_id="roster-1",
        user_id="subject-1",
        conversation_id="conversation-1",
        conversation={},
        messages=_messages(),
        telemetry=telemetry,
        timezone_name="Asia/Tokyo",
    )

    assert len(questions) == 1
    assert questions[0]["event_id"] == "question:request-1"
    assert questions[0]["attachment_count"] == 1
    assert "content" not in questions[0]
    assert answers[0]["measurement_available"] is True
    assert answers[0]["complete_delivery"] is True
    assert answers[0]["measurement_profile"] == "runtime_truth_full"
    assert answers[0]["total_latency_ms"] == 30000
    assert "content" not in answers[0]


def test_history_compiler_preserves_unknown_success_and_explicit_failure() -> None:
    questions, unknown_answers = compile_conversation_history(
        roster_id="roster-1",
        user_id="subject-1",
        conversation_id="conversation-1",
        conversation={},
        messages=_messages(),
        telemetry=TelemetryIndex(),
        timezone_name="Asia/Tokyo",
    )
    assert questions[0]["measurement_profile"] == "firestore_usage_only"
    assert unknown_answers[0]["measurement_available"] is False
    assert unknown_answers[0]["complete_delivery"] is None

    _questions, failed_answers = compile_conversation_history(
        roster_id="roster-1",
        user_id="subject-1",
        conversation_id="conversation-1",
        conversation={},
        messages=_messages(error=True),
        telemetry=TelemetryIndex(),
        timezone_name="Asia/Tokyo",
    )
    assert failed_answers[0]["measurement_available"] is True
    assert failed_answers[0]["complete_delivery"] is False
    assert failed_answers[0]["primary_failure_reason"] == "stream_failed"


def test_history_partitions_follow_monitor_timezone_not_utc_date() -> None:
    messages = _messages()
    messages[0]["timestamp"] = "2026-08-20T15:30:00Z"
    messages[1]["timestamp"] = "2026-08-20T15:31:00Z"

    questions, answers = compile_conversation_history(
        roster_id="roster-1",
        user_id="subject-1",
        conversation_id="conversation-1",
        conversation={},
        messages=messages,
        telemetry=TelemetryIndex(),
        timezone_name="Asia/Tokyo",
    )

    assert questions[0]["question_date"].isoformat() == "2026-08-21"
    assert answers[0]["answer_date"].isoformat() == "2026-08-21"


def test_history_merge_has_no_parallel_table_or_plaintext_content_contract() -> None:
    sql = (Path(__file__).resolve().parents[1] / "sql" / "merge_history.sql").read_text(encoding="utf-8").lower()
    assert "create table" not in sql
    assert "question_events" in sql
    assert "answer_events" in sql
    assert "'firestore_history', 'legacy_audit_history'" in sql
    assert "insert row" not in sql
    for forbidden in ("user_email", "answer_text", "raw_query", " content "):
        assert forbidden not in sql


class _CompletedQuery:
    def result(self):
        return []


class _RecordingBigQuery:
    def __init__(self) -> None:
        self.calls = []

    def query(self, sql, *, job_config, location):
        self.calls.append((sql, job_config, location))
        return _CompletedQuery()


def test_history_apply_binds_exact_target_partition_for_every_daily_merge() -> None:
    client = _RecordingBigQuery()
    job = HistoryRebuildJob.__new__(HistoryRebuildJob)
    job.settings = SimpleNamespace(
        monitor_project_id="project",
        monitor_bq_dataset="dataset",
        monitor_bq_location="US",
        monitor_query_maximum_bytes=1_000_000,
    )
    job.bigquery = client
    rows = HistoryRows(
        questions=[
            {"event_id": "question-1", "question_date": date(2026, 8, 20)},
            {"event_id": "question-2", "question_date": date(2026, 8, 21)},
        ]
    )

    partitions = job.apply(rows)

    assert [item["date"] for item in partitions] == ["2026-08-20", "2026-08-21"]
    assert len(client.calls) == 2
    for expected_date, (sql, config, location) in zip(
        (date(2026, 8, 20), date(2026, 8, 21)), client.calls
    ):
        assert location == "US"
        parameters = {
            parameter["name"]: parameter
            for parameter in config._properties["query"]["queryParameters"]
        }
        assert (
            parameters["history_partition_date"]["parameterValue"]["value"]
            == expected_date.isoformat()
        )
        assert "target.question_date = @history_partition_date" in sql
        assert "target.answer_date = @history_partition_date" in sql
        assert "target.updated_date between date '0001-01-01' and date '9999-12-31'" in sql.lower()


class _Directory:
    def __init__(self, users: list[dict]) -> None:
        self._users = users

    def list_users(self, *, include_inactive: bool = True) -> list[dict]:
        assert include_inactive is True
        return list(self._users)


class _ChatReader:
    def __init__(self, snapshot: FullChatSnapshot) -> None:
        self._snapshot = snapshot

    def full_snapshot(self, *, progress=None) -> FullChatSnapshot:
        if progress is not None:
            progress("firestore_messages_read", 0)
        return self._snapshot


def _history_job(*, users: list[dict], snapshot: FullChatSnapshot) -> HistoryRebuildJob:
    job = HistoryRebuildJob.__new__(HistoryRebuildJob)
    job.settings = type("Settings", (), {"monitor_timezone": "Asia/Tokyo"})()
    roster = []
    for user in users:
        row = {
            "name": "利用者",
            "area": "関西",
            "area_key": "関西",
            "workplace": "大阪",
            "role": "本社MR",
            "label_ids": [],
            "is_active": True,
            **user,
        }
        row.setdefault("_document_id", str(row.get("roster_id") or ""))
        roster.append(row)
    job.directory = _Directory(roster)
    job.chat_reader = _ChatReader(snapshot)
    job.telemetry = lambda **_kwargs: TelemetryIndex()
    job.legacy_audits = lambda **_kwargs: []
    return job


def test_history_identity_does_not_arbitrarily_choose_duplicate_verified_email_roots() -> None:
    user = {
        "roster_id": "roster-1",
        "email": "member@example.com",
        "department": "DM専任",
        "chat_user_id": "",
        "user_id": "",
    }
    snapshot = FullChatSnapshot(
        roots=[
            ChatRootRecord(
                "root-1",
                {"identityVerified": True, "userEmail": "member@example.com", "subject": "s1"},
            ),
            ChatRootRecord(
                "root-2",
                {"identityVerified": True, "userEmail": "member@example.com", "subject": "s2"},
            ),
        ]
    )

    rows = _history_job(users=[user], snapshot=snapshot).compile(
        start=datetime(2026, 8, 1, tzinfo=timezone.utc),
        end=datetime(2026, 9, 1, tzinfo=timezone.utc),
    )

    assert rows.questions == []
    assert rows.unmatched_users == ["roster-1"]
    assert rows.issues["ambiguous_verified_roots"] == 1


def test_history_identity_uses_existing_exact_binding_and_reports_no_ambiguity() -> None:
    user = {
        "roster_id": "roster-1",
        "email": "member@example.com",
        "department": "DM専任",
        "chat_user_id": "root-1",
        "user_id": "subject-1",
    }
    snapshot = FullChatSnapshot(
        roots=[
            ChatRootRecord(
                "root-1",
                {"identityVerified": True, "userEmail": "member@example.com", "subject": "subject-1"},
            ),
            ChatRootRecord(
                "root-2",
                {"identityVerified": True, "userEmail": "member@example.com", "subject": "subject-2"},
            ),
        ],
        conversations=[
            ChatConversationRecord(
                root_id="root-1",
                conversation_id="conversation-1",
                conversation={"updatedAt": "2026-08-20T01:01:00Z"},
                messages=_messages(),
            )
        ],
    )

    rows = _history_job(users=[user], snapshot=snapshot).compile(
        start=datetime(2026, 8, 1, tzinfo=timezone.utc),
        end=datetime(2026, 9, 1, tzinfo=timezone.utc),
    )

    assert len(rows.questions) == 1
    assert rows.unmatched_users == []
    assert rows.issues["ambiguous_verified_roots"] == 0


def test_history_rebuild_keeps_existing_events_after_roster_user_is_deactivated() -> None:
    user = {
        "roster_id": "roster-1",
        "email": "inactive@example.com",
        "department": "DM専任",
        "chat_user_id": "root-1",
        "user_id": "subject-1",
        "is_active": False,
    }
    snapshot = FullChatSnapshot(
        roots=[
            ChatRootRecord(
                "root-1",
                {
                    "identityVerified": True,
                    "userEmail": "inactive@example.com",
                    "subject": "subject-1",
                },
            )
        ],
        conversations=[
            ChatConversationRecord(
                root_id="root-1",
                conversation_id="conversation-1",
                conversation={"updatedAt": "2026-08-20T01:01:00Z"},
                messages=_messages(),
            )
        ],
    )

    rows = _history_job(users=[user], snapshot=snapshot).compile(
        start=datetime(2026, 8, 1, tzinfo=timezone.utc),
        end=datetime(2026, 9, 1, tzinfo=timezone.utc),
    )

    assert len(rows.questions) == 1
    assert rows.questions[0]["roster_id"] == "roster-1"
    assert rows.unmatched_users == []


def test_history_rebuild_isolates_invalid_identities_and_keeps_verified_subjects_without_names() -> None:
    valid_inactive = {
        "roster_id": "valid-inactive",
        "email": "valid-inactive@example.com",
        "department": "DM専任",
        "chat_user_id": "valid-root",
        "user_id": "valid-subject",
        "is_active": False,
    }
    invalid_users = [
        {
            "roster_id": "invalid-active",
            "email": "invalid-active@example.com",
            "department": "DM専任",
            "user_id": "invalid-active-subject",
            "is_active": "false",
        },
        {
            "roster_id": "invalid-email",
            "email": "not-an-email",
            "department": "DM専任",
            "user_id": "invalid-email-subject",
        },
        {
            "_document_id": "actual-document-id",
            "roster_id": "stored-roster-id",
            "email": "mismatch@example.com",
            "department": "DM専任",
            "user_id": "mismatch-subject",
        },
        {
            "roster_id": "missing-name",
            "name": "",
            "email": "missing-name@example.com",
            "department": "DM専任",
            "user_id": "missing-name-subject",
        },
    ]
    snapshot = FullChatSnapshot(
        roots=[
            ChatRootRecord(
                "valid-root",
                {
                    "identityVerified": True,
                    "userEmail": "valid-inactive@example.com",
                    "subject": "valid-subject",
                },
            )
        ],
        conversations=[
            ChatConversationRecord(
                root_id="valid-root",
                conversation_id="valid-conversation",
                conversation={"updatedAt": "2026-08-20T01:01:00Z"},
                messages=_messages(),
            )
        ],
    )
    job = _history_job(users=[valid_inactive, *invalid_users], snapshot=snapshot)
    job.legacy_audits = lambda **_kwargs: [
        {
            "event_ts": datetime(2026, 8, 20, 2, index, tzinfo=timezone.utc),
            "trace_id": f"invalid-trace-{index}",
            "request_id": f"invalid-request-{index}",
            "user_id": user["user_id"],
        }
        for index, user in enumerate(invalid_users)
    ]

    rows = job.compile(
        start=datetime(2026, 8, 1, tzinfo=timezone.utc),
        end=datetime(2026, 9, 1, tzinfo=timezone.utc),
    )

    assert [row["roster_id"] for row in rows.questions] == ["valid-inactive", "missing-name"]
    assert rows.unmatched_users == ["missing-name"]
    assert rows.issues["roster_invalid_is_active"] == 1
    assert rows.issues["roster_invalid_email"] == 1
    assert rows.issues["roster_roster_id_document_mismatch"] == 1
    assert rows.issues["roster_missing_name"] == 1
    assert rows.exclusions["legacy_audit_not_in_roster"] == len(invalid_users) - 1


def test_history_rebuild_excludes_duplicate_normalized_identity_from_root_matching() -> None:
    users = [
        {
            "roster_id": "duplicate-a",
            "email": " Shared@Example.com ",
            "department": "DM専任",
            "chat_user_id": "",
            "user_id": "shared-subject",
        },
        {
            "roster_id": "duplicate-b",
            "email": "shared@example.COM",
            "department": "DM専任",
            "chat_user_id": "",
            "user_id": "shared-subject",
        },
    ]
    snapshot = FullChatSnapshot(
        roots=[
            ChatRootRecord(
                "shared-root",
                {
                    "identityVerified": True,
                    "userEmail": "shared@example.com",
                    "subject": "shared-subject",
                },
            )
        ],
        conversations=[
            ChatConversationRecord(
                root_id="shared-root",
                conversation_id="shared-conversation",
                conversation={"updatedAt": "2026-08-20T01:01:00Z"},
                messages=_messages(),
            )
        ],
    )

    rows = _history_job(users=users, snapshot=snapshot).compile(
        start=datetime(2026, 8, 1, tzinfo=timezone.utc),
        end=datetime(2026, 9, 1, tzinfo=timezone.utc),
    )

    assert rows.questions == []
    assert rows.answers == []
    assert rows.conversations == []
    assert rows.citations == []
    assert rows.unmatched_users == []
    assert rows.issues["roster_duplicate_email"] == 2
    assert rows.issues["roster_duplicate_identity"] == 2
    assert sum(rows.issues.values()) == 4


def test_legacy_audit_migration_preserves_exact_category_but_not_old_success_claim() -> None:
    job = HistoryRebuildJob.__new__(HistoryRebuildJob)
    job.settings = type("Settings", (), {"monitor_timezone": "Asia/Tokyo"})()
    user = {
        "roster_id": "roster-1",
        "user_id": "subject-1",
        "email": "member@example.com",
        "department": "DM専任",
    }
    rows = HistoryRows()
    telemetry = TelemetryIndex.from_records(
        [
            {
                "family": "request_user_metric_json",
                "payload": {
                    "trace_id": "trace-1",
                    "device_class": "desktop",
                    "mode": "internal",
                },
                "source_ts": datetime(2026, 8, 20, 1, 0, tzinfo=timezone.utc),
            }
        ]
    )

    job._merge_legacy_audits(
        rows=rows,
        audits=[
            {
                "event_ts": datetime(2026, 8, 20, 1, 1, tzinfo=timezone.utc),
                "trace_id": "trace-1",
                "request_id": "request-1",
                "user_id": "subject-1",
                "question_category": "product_explanation",
                "has_error": False,
                # Deliberately no old answer_success_flag: it is not selected or trusted.
            }
        ],
        telemetry=telemetry,
        identity_candidates={"subject-1": [user]},
        users_by_email={"member@example.com": [user]},
    )

    assert rows.questions[0]["question_category"] == "product_information"
    assert rows.questions[0]["question_ts"] == datetime(
        2026, 8, 20, 1, 0, tzinfo=timezone.utc
    )
    assert rows.questions[0]["record_origin"] == "legacy_audit_history"
    assert rows.answers[0]["measurement_available"] is False
    assert rows.answers[0]["complete_delivery"] is None
    assert rows.answers[0]["message_persisted"] is None


def test_email_only_legacy_events_require_an_address_observation_at_event_time():
    job = HistoryRebuildJob.__new__(HistoryRebuildJob)
    job.settings = type("Settings", (), {"monitor_timezone": "Asia/Tokyo"})()
    cutover = datetime(2026, 8, 20, tzinfo=timezone.utc)
    user = {"roster_id":"r","user_id":"sub","email":"changed@example.com",
            "identity_email_since":cutover,"identity_email_history":[{"email":"prior@example.com"}]}
    for earlier, expected in (("2026-08-19T00:00:00Z", 0), ("2026-08-20T00:00:00Z", 1)):
        rows = HistoryRows()
        job._merge_legacy_audits(rows=rows, audits=[{"user_id":user["email"],"event_ts":earlier,"trace_id":"sample"}],
            telemetry=TelemetryIndex.from_records([]), identity_candidates={"sub":[user]}, users_by_email={user["email"]:[user]})
        assert len(rows.questions) == expected
        assert rows.exclusions["legacy_email_ownership_unconfirmed_at_event"] == 1 - expected
    user["identity_email_since"] = None
    rows = HistoryRows()
    job._merge_legacy_audits(rows=rows, audits=[{"user_id":user["email"],"event_ts":cutover,"trace_id":"sample"}],
        telemetry=TelemetryIndex.from_records([]), identity_candidates={"sub":[user]}, users_by_email={user["email"]:[user]})
    assert rows.exclusions["legacy_email_ownership_unconfirmed_at_event"] == 1


def test_history_verification_marker_is_owned_by_pipeline_state() -> None:
    source = Path(__file__).resolve().parents[1] / "app" / "jobs" / "rebuild_history.py"
    text = source.read_text(encoding="utf-8")
    assert "source = 'history_rebuild'" in text
    assert "published_run_id" in text
    assert text.index('verification["passed"]') < text.index("job.record_verified_rebuild")


def test_production_history_reads_both_spaces_for_a_verified_management_only_employee():
    from app.settings import Settings

    entry = {"roster_id": "admin-member", "email": "staff@example.com", "department": "管理者",
             "chat_user_id": "first-root", "user_id": "subject", "role": "本社スタッフ"}
    def snapshot(space, root_id):
        return FullChatSnapshot(
            roots=[ChatRootRecord(root_id, {"userEmail": entry["email"], "subject": "subject", "identityVerified": True})],
            conversations=[ChatConversationRecord(root_id, "same", {"spaceId": space}, _messages())],
        )
    job = _history_job(users=[entry], snapshot=snapshot("lcs", "first-root"))
    job.settings = Settings(monitor_misw_chat_collection="misw_chat_users", monitor_misw_source_evidence="checked")
    job.additional_readers = {"misw": _ChatReader(snapshot("misw", "second-root"))}
    rows = job.compile(start=datetime(2026, 8, 1, tzinfo=timezone.utc), end=datetime(2026, 9, 1, tzinfo=timezone.utc))
    assert not rows.issues and not rows.unmatched_users
    assert {(q["space_id"], q["request_id"]) for q in rows.questions} == {("lcs", "request-1"), ("misw", "misw:request-1")}
    assert len({q["event_id"] for q in rows.conversations}) == 2


def test_retired_lcs_audit_request_namespace_cannot_collide_with_misw():
    from app.settings import Settings

    source = {"roster_id": "r", "email": "member@example.com", "user_id": "sub", "chat_user_id": "bound", "department": "DM専任"}
    job = _history_job(users=[source], snapshot=FullChatSnapshot(roots=[
        ChatRootRecord("bound", {"userEmail": source["email"], "subject": "sub", "identityVerified": True})]))
    job.settings = Settings(monitor_lcs_exclusive_start="2026-08-01T00:00:00Z", monitor_lcs_exclusive_end="2026-09-01T00:00:00Z")
    job.legacy_audits = lambda **_kwargs: [{"event_ts": datetime(2026, 8, 20, tzinfo=timezone.utc), "trace_id": "trace",
        "request_id": "misw:q1", "user_id": "sub", "mode": "standard"}]
    rows = job.compile(start=datetime(2026, 8, 1, tzinfo=timezone.utc), end=datetime(2026, 9, 1, tzinfo=timezone.utc))
    assert rows.questions[0]["event_id"] == "question:lcs:misw:q1"
    assert rows.questions[0]["space_id"] == "lcs"
    assert rows.answers[0]["event_id"] == "answer:lcs:misw:q1"


def test_history_correlates_the_exact_trace_and_quarantines_collisions():
    records = [
        {"family": "stream_terminal_json", "payload": {"trace_id": t, "request_id": r, "latency_ms": ms}}
        for r, t, ms in [("shared", "first", 1300), ("shared", "second", 2400),
                          ("third", "collision", 99), ("fourth", "collision", 11)]
    ]
    index = TelemetryIndex.from_records(records)
    assert index.terminal("shared", "first")["latency_ms"] == 1300
    assert index.terminal("shared", "second")["latency_ms"] == 2400
    for ids in (("shared", ""), ("shared", "unknown"), ("third", "collision"), ("", "collision")):
        assert index.terminal(*ids) == {}

    job = HistoryRebuildJob.__new__(HistoryRebuildJob)
    job.settings = SimpleNamespace(monitor_timezone="Asia/Tokyo")
    user = {"roster_id": "employee", "user_id": "subject"}
    audit = {"user_id": "subject", "event_ts": "2026-08-20T09:00:00Z", "request_id": "shared"}
    rows = HistoryRows()
    job._merge_legacy_audits(rows=rows, audits=[{**audit, "trace_id": t} for t in ("first", "second")],
                             telemetry=index, identity_candidates={"subject": [user]}, users_by_email={})
    assert not rows.questions and not rows.answers
    assert rows.issues["legacy_trace_conflict"] == 2


def test_python_full_rebuild_retires_all_production_write_entrypoints(monkeypatch):
    from app.jobs import rebuild_history
    import sys
    import pytest
    job = HistoryRebuildJob.__new__(HistoryRebuildJob)
    job.settings = SimpleNamespace(monitor_project_id="lcs-developer-483404")
    with pytest.raises(ValueError, match="retired for production"):
        job.apply(HistoryRows())
    with pytest.raises(ValueError, match="retired for production"):
        job.record_verified_rebuild(confirmation="local", data_through=datetime.now(timezone.utc))
    monkeypatch.setattr(rebuild_history, "get_settings", lambda: job.settings)
    monkeypatch.setattr(sys, "argv", ["rebuild_history", "--apply", "--credential-file", "/never-read"])
    with pytest.raises(SystemExit) as err:
        rebuild_history.main()
    assert err.value.code == 2


def test_retired_lcs_trace_does_not_enrich_another_space_even_with_the_same_owner():
    job = HistoryRebuildJob.__new__(HistoryRebuildJob)
    job.settings = SimpleNamespace(monitor_timezone="Asia/Tokyo")
    user = {"user_id": "subject", "roster_id": "r"}
    misw = {**user, "space_id": "misw", "conversation_id": "c", "turn_id": "t",
            "trace_id": "collision", "request_id": "misw:other", "mode": "internal"}
    rows = HistoryRows(questions=[misw.copy()])
    job._merge_legacy_audits(rows=rows, audits=[{**user, "trace_id": "collision", "event_ts": "2026-08-20T09:00:00Z",
        "conversation_id": "c", "turn_id": "t", "mode": "websearch", "question_category": "product_explanation"}],
        telemetry=TelemetryIndex(), identity_candidates={"subject": [user]}, users_by_email={})
    assert rows.questions[0] == misw
    assert rows.questions[1]["request_id"] == "legacy:collision"
    assert rows.answers[0]["request_id"] == "legacy:collision"


def test_malformed_delivery_counters_are_not_success_evidence():
    from app.jobs.rebuild_history import _runtime_measurement
    for invalid in (-1, True, 1.5, None):
        result = _runtime_measurement(terminal="final", runtime_status="completed", assistant_error=False,
            message_persisted=True, truth={"demand_delivery_state_counts": {"delivered": 1, "omitted": invalid, "partial": 0},
                                          "demand_system_fault_counts": {}})
        assert result["measurement_available"] is False
        assert result["complete_delivery"] is None


def test_known_runtime_delivery_defect_with_partial_counters_still_rules_out_success():
    from app.jobs.rebuild_history import _runtime_measurement
    outcome = _runtime_measurement(terminal="", runtime_status="", assistant_error=False, message_persisted=None,
                                   truth={"demand_delivery_state_counts": {"omitted": 1}})
    assert outcome["measurement_available"] is True and outcome["complete_delivery"] is False
    assert outcome["measurement_profile"] == "runtime_failure"
