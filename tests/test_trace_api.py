from fastapi.testclient import TestClient
from person_number_fixtures import TestNumberDirectory, expected_number

from app.dependencies import (
    get_conversation_history_repository,
    get_user_directory_repository,
)
from app.main import app
from app.settings import get_settings


class _Directory(TestNumberDirectory):
    def __init__(
        self,
        department: str,
        *,
        is_active: object = True,
        email: str = "user@example.com",
    ) -> None:
        self.department = department
        self.is_active = is_active
        self.email = email

    def get_user(self, _roster_id: str):
        return {
            "roster_id": "roster_1",
            "email": self.email,
            "role": "本社スタッフ",
            "department": self.department,
            "is_active": self.is_active,
            "chat_user_id": "chat_1",
        }

    def list_users(self, *, include_inactive: bool = True):
        assert include_inactive is True
        return [self.get_user("roster_1")]


class _CollectionDirectory(TestNumberDirectory):
    def __init__(self, users: list[dict]) -> None:
        self.users = users

    def list_users(self, *, include_inactive: bool = True):
        assert include_inactive is True
        return list(self.users)


class _Conversations:
    def for_space(self, space):
        return self if space == "lcs" else None

    def resolve_owner(self, user):
        return "ready", user["chat_user_id"]

    def list_messages(self, **_kwargs):
        return {
            "messages": [{
                "messageId": "m1",
                "timestampJst": "2026-08-24 10:00:00",
                "role": "user",
                "roleLabel": "ユーザー",
                "content": "質問",
                "mode": "internal",
                "feedback": "none",
                "status": "done",
            }],
            "page": {"nextCursor": ""},
        }


def _local_settings():
    return get_settings().model_copy(
        update={
            "monitor_admin_allowlist": "admin@example.com",
            "monitor_allow_unverified_local": True,
        }
    )


def test_trace_scope_is_derived_from_governed_user_map_scope_not_stored_flags() -> None:
    app.dependency_overrides[get_settings] = _local_settings
    app.dependency_overrides[get_user_directory_repository] = lambda: _Directory("DM本社")
    app.dependency_overrides[get_conversation_history_repository] = _Conversations
    client = TestClient(app)
    headers = {"x-monitor-admin-email": "admin@example.com"}
    try:
        response = client.get(
            "/api/trace/messages?roster_id=roster_1&conversation_id=conv_1",
            headers=headers,
        )
        assert response.status_code == 200
        assert response.json()["messages"][0]["messageId"] == "m1"

        app.dependency_overrides[get_user_directory_repository] = lambda: _Directory("管理者")
        assert client.get(
            "/api/trace/messages?roster_id=roster_1&conversation_id=conv_1",
            headers=headers,
        ).status_code == 200

        app.dependency_overrides[get_user_directory_repository] = lambda: _Directory("未知部門")
        assert client.get(
            "/api/trace/messages?roster_id=roster_1&conversation_id=conv_1",
            headers=headers,
        ).status_code == 404
    finally:
        app.dependency_overrides.clear()


def test_inactive_user_cannot_open_conversations_or_messages_by_direct_url() -> None:
    app.dependency_overrides[get_settings] = _local_settings
    app.dependency_overrides[get_user_directory_repository] = lambda: _Directory(
        "DM専任", is_active=False
    )
    app.dependency_overrides[get_conversation_history_repository] = _Conversations
    client = TestClient(app)
    headers = {"x-monitor-admin-email": "admin@example.com"}
    try:
        assert client.get(
            "/api/trace/conversations?roster_id=roster_1",
            headers=headers,
        ).status_code == 404
        assert client.get(
            "/api/trace/messages?roster_id=roster_1&conversation_id=conv_1",
            headers=headers,
        ).status_code == 404
    finally:
        app.dependency_overrides.clear()


def test_trace_fails_closed_for_non_boolean_activity_and_identity_blockers() -> None:
    app.dependency_overrides[get_settings] = _local_settings
    app.dependency_overrides[get_conversation_history_repository] = _Conversations
    client = TestClient(app)
    headers = {"x-monitor-admin-email": "admin@example.com"}
    try:
        for directory in (
            _Directory("DM専任", is_active="false"),
            _Directory("DM専任", is_active=1),
            _Directory("DM専任", email="invalid-email"),
        ):
            app.dependency_overrides[get_user_directory_repository] = lambda directory=directory: directory
            response = client.get(
                "/api/trace/messages?roster_id=roster_1&conversation_id=conv_1",
                headers=headers,
            )
            assert response.status_code == 404

        app.dependency_overrides[get_user_directory_repository] = lambda: _Directory(
            "DM専任",
            is_active=True,
        )
        assert client.get(
            "/api/trace/messages?roster_id=roster_1&conversation_id=conv_1",
            headers=headers,
        ).status_code == 200
    finally:
        app.dependency_overrides.clear()


def test_trace_fails_closed_for_duplicate_identity_but_keeps_other_users() -> None:
    duplicate = {
        "name": "重複利用者",
        "area": "関西",
        "area_key": "関西",
        "workplace": "大阪",
        "role": "本社スタッフ",
        "department": "DM専任",
        "label_ids": [],
        "is_active": True,
        "chat_user_id": "duplicate-chat",
        "user_id": "duplicate-subject",
    }
    safe = {
        **duplicate,
        "roster_id": "safe",
        "email": "safe@example.com",
        "chat_user_id": "safe-chat",
        "user_id": "safe-subject",
    }
    directory = _CollectionDirectory([
        {
            **duplicate,
            "roster_id": "duplicate-a",
            "email": " Shared@Example.com ",
        },
        {
            **duplicate,
            "roster_id": "duplicate-b",
            "email": "shared@example.COM",
        },
        safe,
    ])
    app.dependency_overrides[get_settings] = _local_settings
    app.dependency_overrides[get_user_directory_repository] = lambda: directory
    app.dependency_overrides[get_conversation_history_repository] = _Conversations
    client = TestClient(app)
    headers = {"x-monitor-admin-email": "admin@example.com"}
    try:
        for roster_id in ("duplicate-a", "duplicate-b"):
            response = client.get(
                f"/api/trace/messages?roster_id={roster_id}&conversation_id=conv_1",
                headers=headers,
            )
            assert response.status_code == 404

        response = client.get(
            "/api/trace/messages", params={"roster_id": expected_number("safe"), "conversation_id": "conv_1"},
            headers=headers,
        )
        assert response.status_code == 200
        assert response.json()["messages"][0]["messageId"] == "m1"
    finally:
        app.dependency_overrides.clear()


def test_admin_can_read_inactive_history_without_changing_employee_status():
    app.dependency_overrides[get_settings] = _local_settings
    app.dependency_overrides[get_conversation_history_repository] = _Conversations
    from app.security.management_refs import ManagementRefs
    key = bytes(range(32))
    ref = ManagementRefs(key, "admin@example.com").encode("roster_1")
    url = f"/api/trace/messages?management_ref={ref}&conversation_id=conv_1&view=inactive_management"
    legacy_url = "/api/trace/messages?roster_id=roster_1&conversation_id=conv_1&view=inactive_management"
    headers = {"x-monitor-admin-email": "admin@example.com"}
    try:
        client = TestClient(app)
        for is_active, expected in ((False, 200), (True, 404), ("false", 404)):
            directory = _Directory("DM専任", is_active=is_active)
            directory.management_reference_key = key
            app.dependency_overrides[get_user_directory_repository] = lambda: directory
            assert client.get(legacy_url, headers=headers).status_code == 404
            assert client.get(url, headers=headers).status_code == expected
        assert client.get(url).status_code in (401, 403)
    finally:
        app.dependency_overrides.clear()


def test_analysis_title_omits_owner_identity_and_preserves_other_conversation_titles():
    class History(_Conversations):
        def conversation_page(self, **_kwargs):
            titles = ["試験 社員　甲 のメモ", "USER@EXAMPLE.COMの履歴", "商品説明"]
            return {"status": "ready", "page": {"nextCursor": ""}, "conversations": [
                {"conversationId": str(index), "title": title, "messageCount": 1,
                 "updatedAt": "", "updatedAtJst": ""}
                for index, title in enumerate(titles)
            ]}

    employee = {**_Directory("DM本社").get_user("roster_1"), "name": "試験社員甲"}
    app.dependency_overrides[get_settings] = _local_settings
    app.dependency_overrides[get_user_directory_repository] = lambda: _CollectionDirectory([employee])
    app.dependency_overrides[get_conversation_history_repository] = History
    try:
        response = TestClient(app).get("/api/trace/conversations?roster_id=roster_1",
                                       headers={"x-monitor-admin-email": "admin@example.com"})
        assert response.status_code == 200
        assert [row["title"] for row in response.json()["conversations"]] == ["", "", "商品説明"]
    finally:
        app.dependency_overrides.clear()


def test_live_trace_reads_one_user_after_cold_load_and_sees_legacy_edits(monkeypatch):
    import os
    from uuid import uuid4

    import pytest
    from google.api_core.exceptions import ServiceUnavailable
    from google.auth.credentials import AnonymousCredentials
    from google.cloud import firestore
    from app.repositories import trace_roster
    from app.repositories.user_directory import UserDirectoryRepository

    if not os.getenv("FIRESTORE_EMULATOR_HOST", "").startswith(("127.0.0.1:", "localhost:")):
        pytest.skip("loopback Firestore emulator required")
    client = firestore.Client(project="demo-trace-" + uuid4().hex[:14], credentials=AnonymousCredentials())
    directory = UserDirectoryRepository(_local_settings(), client=client)
    people = directory._user_collection()
    row = _Directory("DM専任").get_user("roster_1")
    users = {"roster_1": row, "roster_2": {**row, "roster_id": "roster_2", "email": "two@example.invalid", "chat_user_id": "chat_2"}}
    for key, user in users.items():
        people.document(key).set(user)
    lookups = []
    def count_build(rows, owner):
        rows = list(rows)
        lookups.append(len(rows))
        return build(rows, owner)
    build = trace_roster.trace_lookup
    monkeypatch.setattr(trace_roster, "trace_lookup", count_build)
    number = expected_number("roster_1")
    index = directory._trace_roster
    try:
        assert directory.trace_user(number, "analysis")["roster_id"] == "roster_1"
        assert directory.trace_user(number, "analysis")["roster_id"] == "roster_1"
        assert lookups == [2]
        # An out-of-band edit bypasses every Monitor writer and its unique claims.
        people.document("roster_2").update({"email": " USER@EXAMPLE.COM "})
        assert directory.trace_user(number, "analysis") is None
        people.document("roster_2").delete()
        assert directory.trace_user(number, "analysis")["roster_id"] == "roster_1"
        people.document("roster_1").update({"is_active": False})
        assert directory.trace_user(number, "analysis") is None
        assert directory.trace_user("roster_1", "inactive_management")["roster_id"] == "roster_1"
        index._close()  # Cloud Run instance idle / expired stream
        assert directory.trace_user(number, "analysis") is None
        people.document("roster_1").update({"is_active": True})
        assert directory.trace_user(number, "analysis")["roster_id"] == "roster_1"
        def disconnected(_):
            raise ServiceUnavailable("simulated disconnected watch")
        monkeypatch.setattr(index, "_synchronize", disconnected)
        people.document("roster_1").delete()
        assert directory.trace_user(number, "analysis") is None
    finally:
        index._close()
        client.close()
