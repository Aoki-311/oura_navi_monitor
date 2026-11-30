"""Serve the real Monitor on loopback using a disposable Firestore emulator and local analytics rows."""
import os
from collections import Counter
from datetime import datetime, timedelta, timezone
from ipaddress import ip_address
from pathlib import Path

import uvicorn
from fastapi import HTTPException
from e2e.local_iap import install_local_iap
from google.auth.credentials import AnonymousCredentials
from google.cloud import firestore

from app.dependencies import get_analytics_repository, get_analytics_service, get_conversation_history_repository, get_export_job_repository
from app.dependencies import get_user_directory_repository, get_user_management_service
from app.main import app
from app.jobs.project_firestore import FirestoreProjector
from app.refresh_policy import REFRESH_POLICY
from app.repositories.conversation_history import ConversationHistoryRepository
from app.repositories.export_jobs import ExportJobRepository
from app.repositories.news_usage_repository import NewsUsageRepository
from app.repositories.user_directory import UserDirectoryRepository
from app.routers.news_usage import get_news_usage_service
from app.routers.rag_versions import service as get_materials_service, upload_service
from app.services.news_usage_service import NewsUsageService
from app.services.user_management import UserManagementService
from app.settings import Settings, get_settings
from test_analytics_service import AnalyticsService, _Analytics  # PYTHONPATH=.:tests


def local_app(*, replay=False, presentation="", history_fixture=None):
    endpoint = os.environ["FIRESTORE_EMULATOR_HOST"].split(":")
    if len(endpoint) != 2 or not ip_address(endpoint[0]).is_loopback or not endpoint[1].isdigit():
        raise ValueError("A local Firestore emulator is required")
    if presentation not in {"", "fresh", "stale"} or (replay and presentation):
        raise ValueError("Select one local fixture")
    with_news = bool(replay or presentation or history_fixture)
    project = f"demo-monitor-fixture-{os.getpid()}" if with_news else "demo-monitor-browser"
    client = firestore.Client(project=project, credentials=AnonymousCredentials())
    settings = Settings(_env_file=None, monitor_news_usage_source_service="lcs-rag-app" if with_news else "",
                        monitor_news_usage_start_at=(datetime.now(timezone.utc) - timedelta(days=6)).isoformat() if with_news else "",
                        monitor_analytics_start_at=(datetime.now(timezone.utc) - timedelta(days=90)).isoformat(),
                        monitor_admin_allowlist="admin@example.invalid", monitor_allow_unverified_local=True)
    if history_fixture:
        settings = settings.model_copy(update={"monitor_analytics_start_at": history_fixture.start.isoformat(),
                                              "monitor_news_usage_start_at": history_fixture.start.isoformat()})
    directory = UserDirectoryRepository(settings, client=client)
    now = datetime.now(timezone.utc)
    age = timedelta(minutes=REFRESH_POLICY.freshness_stale_after_minutes + 30) if presentation == "stale" else timedelta()
    watermark = now - age
    if history_fixture:
        rows, news_repository = history_fixture.seed(settings, directory, client, now)
    elif presentation:
        from e2e.presentation_fixture import presentation_facts
        seed = first_batch_fixture(settings, directory, client, now)[0]
        rows, news_repository = presentation_facts(seed, directory.get_user(seed["roster_id"]), now, watermark)
    elif replay:
        from e2e.replay_browser_fixture import replay_facts
        rows, news_repository = replay_facts(settings, directory, client, now)
    else:
        rows = first_batch_fixture(settings, directory, client, now)

    class Publication:
        def publication_snapshot(self):
            return {"published_run_id": "browser-local", "data_through": watermark, "updated_at": watermark, "latest_run_status": "succeeded"}

    class LocalFacts(_Analytics):
        def published_person_activity(self, family):
            if family == "chat":
                counts = Counter((row["roster_id"], row.get("space_id") or "unattributed")
                                 for row in self.rows if row.get("valid_question", True))
            elif with_news:
                counts = Counter((row["roster_id"], "news") for row in news_repository.events.values())
            else:
                return "", {}, set()
            return now.isoformat(), counts, {row["roster_id"] for row in directory.list_users()}

        def overview_events(self, *, window, **kwargs):
            return [row for row in self.rows if window.start_utc <= row["question_ts"] < window.end_utc]

        def user_log_events(self, *, window, roster_ids, published_run_id, include_message_ids):
            assert published_run_id == "browser-local"
            return sorted((row for row in self.overview_events(window=window)
                           if row["roster_id"] in roster_ids and row.get("valid_question", True)),
                          key=lambda row: (row["question_ts"], row["roster_id"], row.get("question_event_id", "")))

        def user_detail_events(self, *, roster_id, **kwargs):
            return [row for row in self.overview_events(**kwargs) if row["roster_id"] == roster_id]

    if os.environ.get("MONITOR_LOCAL_BULK_CSV") == "1":
        from e2e.export_storage_fixture import seed_export_roster
        settings.monitor_admin_allowlist += ",second@example.invalid"
        seed_export_roster(directory.get_user(rows[0]["roster_id"]),
                           client.collection(settings.monitor_firestore_user_collection), client)
    facts = LocalFacts(rows)
    if history_fixture:
        history_fixture.attach(app, facts)
    analytics = AnalyticsService(analytics=facts, pipeline=Publication(), directory=directory, settings=settings)
    from e2e.export_storage_fixture import local_export_files
    export_repository = ExportJobRepository
    if clock_file := os.environ.get("MONITOR_LOCAL_EXPORT_CLOCK"):
        class ClockedExportRepository(ExportJobRepository):
            @staticmethod
            def now():
                return datetime.fromisoformat(Path(clock_file).read_text().strip()).astimezone(timezone.utc)

        export_repository = ClockedExportRepository
    exports = export_repository(settings, client=client, files=local_export_files())
    history_repository = ConversationHistoryRepository(settings, client=client)
    management = UserManagementService(directory=directory)
    news = NewsUsageService(repository=news_repository if with_news else NewsUsageRepository(settings),
                            settings=settings, directory=directory)
    def offline_materials():
        raise HTTPException(404, "Material operations are outside this local fixture")

    install_local_iap(app, settings)

    app.dependency_overrides.update({
        get_settings: lambda: settings, get_user_directory_repository: lambda: directory,
        get_analytics_repository: lambda: facts, get_analytics_service: lambda: analytics, get_conversation_history_repository: lambda: history_repository,
        get_export_job_repository: lambda: exports, get_user_management_service: lambda: management,
        get_news_usage_service: lambda: news, get_materials_service: offline_materials, upload_service: offline_materials,
    })
    return app


def first_batch_fixture(settings, directory, client, now):
    employee_key = ("legacy.employee@example.invalid" if os.environ.get("MONITOR_LOCAL_PRIVATE_PERSON") == "1"
                    else "roster_11111111111111111111")
    employee_chat = "legacy-employee-chat" if "@" in employee_key else employee_key
    private_label = "label_private_marker"
    client.collection(settings.monitor_firestore_label_collection).document(private_label).set({
        "label_id": private_label, "name": "管理専用個人タグ", "color": "#23d28f", "is_active": True, "updated_at": now,
    })
    for rid, name, email in [(employee_key, "試験社員甲", "employee-a@example.invalid"),
                             ("local-02", "試験社員乙", "employee-b@example.invalid")]:
        chat_key = employee_chat if rid == employee_key else rid
        client.collection(settings.monitor_firestore_user_collection).document(rid).set({
            "roster_id": rid, "name": name, "email": email,
            "area": "関西", "area_key": "関西", "workplace": "大阪", "role": "社員MR",
            "department": "MR(DM)", "mr_experience": "1年", "label_ids": [private_label] if name == "試験社員甲" else [], "is_active": True,
            "updated_at": now, "chat_user_id": chat_key, "user_id": f"sub-{chat_key}", "identity_bound_at": now,
        })
        client.collection("chat_users").document(chat_key).set({
            "identityVerified": True, "subject": f"sub-{chat_key}", "userEmail": email,
        })
    # An employee changed their verified address after a second, unbound row
    # was added. Run the actual binding pass to populate the management alert.
    for rid, name, email, subject, root in [
        ("merge-owner", "試験社員丙", "binding-old@example.invalid", "subject-merge", "merge-root"),
        ("merge-duplicate", "試験社員丁", "binding-new@example.invalid", "", ""),
    ]:
        client.collection(settings.monitor_firestore_user_collection).document(rid).set({
            "roster_id": rid, "name": name, "email": email, "role": "社員MR", "department": "MR(DM)",
            "area": "関西", "area_key": "関西", "workplace": "大阪", "is_active": True, "label_ids": [],
            "user_id": subject, "chat_user_id": root, "updated_at": now,
        })
    client.collection("chat_users").document("merge-root").set({
        "identityVerified": True, "subject": "subject-merge", "userEmail": "binding-new@example.invalid",
    })
    FirestoreProjector(settings, firestore_client=client, directory=directory).resolve_chat_identities()
    chat = client.collection("chat_users").document(employee_chat).collection("conversations").document("edited")
    chat.set({"title": "試験 社員甲 の編集と再生成", "createdAt": now, "updatedAt": now, "messageCount": 2,
              "spaceId": "lcs", "attemptContractVersion": 1})
    history = [
        ("u-1", "t1", "user", "Q1 original"), ("a-1", "t1", "assistant", "A1 original"),
        ("u-2", "t2", "user", "Q2 followup"), ("a-2", "t2", "assistant", "A2 original"),
        ("a-3", "t2", "assistant", "A2 regenerated"), ("u-1e", "t1", "user", "Q1 edited"),
        ("a-5", "t1", "assistant", "A1 for edited Q1"),
    ]
    for i, (key, turn, role, content) in enumerate(history):
        chat.collection("messages").document(key).set({
            "turnId": turn, "role": role, "content": content, "status": "done", "timestamp": now + timedelta(seconds=i),
        })
    for seq, (turn, user, assistant, anchor) in enumerate([
        ("t1", "u-1e", "a-5", {}),
        ("t2", "u-2", "a-3", {"turn_id": "t1", "accepted_version": 1,
                              "user_message_id": "u-1", "assistant_message_id": "a-1"}),
    ], start=1):
        chat.collection("turns").document(turn).set({"schemaVersion": 1, "sequence": seq,
            "acceptedVersion": 2, "acceptedUserMessageId": user, "acceptedAssistantMessageId": assistant,
            "latestUserMessageId": user, "latestAssistantMessageId": assistant, "parentAnchor": anchor})

    jst = timezone(timedelta(hours=9))
    midnight = now.astimezone(jst).replace(hour=0, minute=0, second=0, microsecond=0)
    timestamp = max(midnight, now - timedelta(seconds=90))
    return [{"roster_id": employee_key, "user_id": f"sub-{employee_chat}", "valid_question": True, "question_ts": timestamp,
                         "question_date": timestamp.astimezone(timezone(timedelta(hours=9))).date().isoformat(),
                         "space_id": "lcs", "conversation_id": "edited", "turn_id": "t1", "request_id": "r1",
                         "mode": "internal", "device_class": "desktop"}]


if __name__ == "__main__":
    uvicorn.run(
        local_app(replay=os.environ.get("MONITOR_LOCAL_REPLAY") == "1",
                  presentation=os.environ.get("MONITOR_LOCAL_PRESENTATION", "")),
        host="127.0.0.1", port=int(os.environ.get("MONITOR_LOCAL_PORT", "18439")),
        access_log=os.environ.get("MONITOR_LOCAL_ACCESS_LOG", "1") != "0",
    )
