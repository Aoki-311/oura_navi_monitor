"""Run the recovery recipe against local Firestore and the archived version's SQL repository doubles."""
import argparse
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import re
import subprocess
import sys
from uuid import uuid4
from zoneinfo import ZoneInfo


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", type=Path, required=True)
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    if os.getenv("K_SERVICE") or not re.fullmatch(r"127\.0\.0\.1:[1-9][0-9]*", os.getenv("FIRESTORE_EMULATOR_HOST", "")):
        parser.error("an isolated loopback Firestore emulator is required")
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root))
    from e2e.rehearse_csv_rollback import BASE_SHA, stage_source

    stage = args.stage.resolve()
    stage.mkdir(exist_ok=False)
    stage_source(stage)
    for name in ("test_analytics_service", "test_news_usage_service", "test_news_usage_dashboard"):
        (stage / (name + ".py")).write_bytes(subprocess.check_output(
            ["git", "show", f"{BASE_SHA}:tests/{name}.py"], cwd=root))
    os.chdir(stage)
    sys.path.insert(0, str(stage))
    from google.auth.credentials import AnonymousCredentials
    from google.cloud import firestore
    import uvicorn
    from app.dependencies import (get_analytics_service, get_conversation_history_repository, get_export_job_repository,
                                  get_user_directory_repository, get_user_management_service)
    from app.main import app
    from app.repositories.conversation_history import ConversationHistoryRepository
    from app.repositories.export_jobs import ExportJobRepository
    from e2e.export_storage_fixture import local_export_files
    from app.repositories.news_usage_repository import NewsUsageConfiguration
    from app.repositories.user_directory import UserDirectoryRepository
    from app.routers.news_usage import get_news_usage_service
    from app.services.news_usage_service import NewsUsageService
    from app.services.user_management import UserManagementService
    from app.settings import Settings, get_settings
    from e2e.local_iap import install_local_iap
    from test_analytics_service import AnalyticsService, _Analytics, _Pipeline
    from test_news_usage_dashboard import news_event, repository
    from test_news_usage_service import _roster

    if Path(sys.modules["app.main"].__file__).resolve().parents[1] != stage:
        raise RuntimeError("expected staged recovery application")
    now = datetime.now(timezone.utc)
    first = now - timedelta(days=14)
    event_at = now - timedelta(minutes=10)
    settings = Settings(_env_file=None, monitor_admin_allowlist="admin@example.invalid",
                        monitor_allow_unverified_local=True, monitor_analytics_start_at=first.isoformat(),
                        monitor_news_usage_start_at=first.isoformat(), monitor_news_usage_source_service="lcs-rag-app")
    client = firestore.Client(project="demo-monitor-recovery-" + uuid4().hex[:8], credentials=AnonymousCredentials())
    directory = UserDirectoryRepository(settings, client=client)
    key_mode = os.getenv("MONITOR_LOCAL_RECOVERY_KEY", "")
    rid = {"email": "old.recovery.employee@example.invalid", "numeric": "local-03", "": "roster_" + "a" * 20}[key_mode]
    name, email = "回退検証社員", "recovery-employee@example.invalid"
    directory.put_user({"roster_id": rid, "name": name, "email": email, "area": "関西", "area_key": "関西",
                        "workplace": "大阪", "role": "社員MR", "department": "MR(DM)", "mr_experience": "1年",
                        "user_id": "user-stable-1", "chat_user_id": "recovery-chat", "label_ids": [],
                        "is_active": True, "updated_at": first})
    analytics = AnalyticsService(analytics=_Analytics([{"roster_id": rid, "valid_question": True,
        "question_ts": event_at, "question_date": event_at.astimezone(ZoneInfo("Asia/Tokyo")).date().isoformat()}]),
        pipeline=_Pipeline(), directory=directory, settings=settings)
    member = {**_roster()[0], "roster_id": rid, "name": name, "email": email, "role": "社員MR"}
    event = news_event("detail_view", 1, roster_id=rid, occurred_at=event_at, source_service="lcs-rag-app",
                       usage_date_jst=event_at.astimezone(ZoneInfo("Asia/Tokyo")).date(), publication_data_through=now)
    source = repository([event], [member])
    publication = {**source.publications[0], "data_through": now, "updated_at": now,
                   "measurement_start_at": first, "source_service": "lcs-rag-app"}
    source.configuration = lambda: NewsUsageConfiguration(state="enabled", source_service="lcs-rag-app", measurement_start_at=first)
    source.publication_snapshot = lambda **kwargs: publication.copy()
    news = NewsUsageService(repository=source, settings=settings, directory=directory)
    management = UserManagementService(directory=directory)
    exports = ExportJobRepository(settings, client=client, files=local_export_files())
    conversations = ConversationHistoryRepository(settings, client=client)
    install_local_iap(app, settings)
    app.dependency_overrides.update({get_settings: lambda: settings, get_user_directory_repository: lambda: directory,
        get_user_management_service: lambda: management, get_analytics_service: lambda: analytics,
        get_conversation_history_repository: lambda: conversations, get_news_usage_service: lambda: news,
        get_export_job_repository: lambda: exports})
    uvicorn.run(app, host="127.0.0.1", port=args.port, access_log=False)


if __name__ == "__main__":
    main()
