from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest

from app.repositories.user_directory import UserDirectoryRepository
from app.domain.management_errors import ManagementError, revision_text
from app.settings import Settings


class _Snapshot:
    def __init__(self, reference: "_DocumentReference") -> None:
        self._reference = reference

    @property
    def exists(self) -> bool:
        return self._reference.document_id in self._reference.store

    @property
    def id(self) -> str:
        return self._reference.document_id

    def to_dict(self) -> dict[str, Any] | None:
        value = self._reference.store.get(self._reference.document_id)
        return dict(value) if value is not None else None


class _DocumentReference:
    @property
    def id(self):
        return self.document_id

    def __init__(self, client: "_Client", collection: str, document_id: str) -> None:
        self._client = client
        self.collection = collection
        self.document_id = document_id

    @property
    def store(self) -> dict[str, dict[str, Any]]:
        return self._client.data.setdefault(self.collection, {})

    def get(self, *, transaction: Any | None = None) -> _Snapshot:
        del transaction
        return _Snapshot(self)

    def delete(self) -> None:
        self.store.pop(self.document_id, None)

    def set(self, value: dict[str, Any]) -> None:
        self.store[self.document_id] = dict(value)


class _Query:
    def __init__(
        self,
        client: "_Client",
        collection: str,
        *,
        filters: list[Any] | None = None,
        limit_count: int | None = None,
    ) -> None:
        self._client = client
        self._collection = collection
        self._filters = list(filters or [])
        self._limit_count = limit_count

    def where(self, *, filter: Any) -> "_Query":
        return _Query(
            self._client,
            self._collection,
            filters=[*self._filters, filter],
            limit_count=self._limit_count,
        )

    def limit(self, count: int) -> "_Query":
        return _Query(
            self._client,
            self._collection,
            filters=self._filters,
            limit_count=count,
        )

    def stream(self) -> list[_Snapshot]:
        snapshots: list[_Snapshot] = []
        for document_id, payload in self._client.data.get(self._collection, {}).items():
            matched = True
            for condition in self._filters:
                actual = payload.get(condition.field_path)
                if condition.op_string == "==":
                    matched = actual == condition.value
                elif condition.op_string == "array_contains":
                    matched = condition.value in list(actual or [])
                else:  # pragma: no cover - repository uses only these operators
                    raise AssertionError(f"unsupported fake query operator: {condition.op_string}")
                if not matched:
                    break
            if matched:
                snapshots.append(
                    _Snapshot(_DocumentReference(self._client, self._collection, document_id))
                )
            if self._limit_count is not None and len(snapshots) >= self._limit_count:
                break
        return snapshots


class _Collection(_Query):
    def __init__(self, client: "_Client", collection: str) -> None:
        super().__init__(client, collection)

    def document(self, document_id: str) -> _DocumentReference:
        return _DocumentReference(self._client, self._collection, document_id)


class _Transaction:
    def set(self, reference: _DocumentReference, payload: dict[str, Any]) -> None:
        reference.store[reference.document_id] = dict(payload)

    def delete(self, reference: _DocumentReference) -> None:
        reference.store.pop(reference.document_id, None)

    def update(self, reference: _DocumentReference, payload: dict[str, Any]) -> None:
        if reference.document_id not in reference.store:
            raise ValueError("document not found")
        reference.store[reference.document_id].update(dict(payload))

    def get(self, query: _Query) -> list[_Snapshot]:
        return query.stream()


class _Client:
    def get_all(self, refs, *, transaction=None, field_paths=None):
        return [ref.get() for ref in refs]

    def __init__(self) -> None:
        self.data: dict[str, dict[str, dict[str, Any]]] = {}

    def collection(self, name: str) -> _Collection:
        return _Collection(self, name)

    @staticmethod
    def transaction() -> _Transaction:
        return _Transaction()


@pytest.fixture(autouse=True)
def _execute_transaction_body(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "app.repositories.user_directory.firestore.transactional",
        lambda function: function,
    )


def _repository() -> tuple[UserDirectoryRepository, _Client]:
    client = _Client()
    settings = Settings(
        monitor_project_id="test-project",
    )
    return UserDirectoryRepository(settings, client=client), client


def test_anonymous_number_collision_survives_restart_and_archive():
    directory, client = _repository()
    first = "roster_" + "abcde" + "1" * 15
    second = "roster_" + "abcde" + "2" * 15
    directory.put_user(_user(first, "first@example.com"))
    first_number = directory.ensure_analytics_numbers([first])[first]
    assert first_number == "abcde"
    # Archive releases neither reservation. A new identity with the same prefix gets another number.
    client.data["monitor_users"][first]["is_deleted"] = True
    directory.put_user(_user(second, "second@example.com"))
    old_and_new = directory.ensure_analytics_numbers([second, first])
    assert len(set(old_and_new.values())) == 2 and all(len(code) == 5 for code in old_and_new.values())
    assert old_and_new[first] == first_number
    restarted = UserDirectoryRepository(directory._settings, client=client)
    assert restarted.ensure_analytics_numbers([first, second]) == old_and_new
    assert all("analytics_number" not in row for row in client.data["monitor_users"].values())


def _user(
    roster_id: str,
    email: str,
    user_id: str = "",
    *,
    label_ids: list[str] | None = None,
) -> dict[str, Any]:
    now = datetime(2026, 8, 24, tzinfo=timezone.utc)
    return {
        "roster_id": roster_id,
        "email": email,
        "name": roster_id,
        "user_id": user_id,
        "chat_user_id": "",
        "label_ids": list(label_ids or []),
        "is_active": True,
        "updated_at": now,
    }


def _change(change_id: str, action: str, target_id: str) -> dict[str, Any]:
    return {
        "change_id": change_id,
        "action": action,
        "target_type": "user",
        "target_id": target_id,
        "updated_at": datetime(2026, 8, 24, tzinfo=timezone.utc),
        "updated_by": "system@example.com",
    }


def test_role_edit_preserves_orphaned_labels_and_rechecks_new_assignments_transactionally():
    repository, client = _repository()
    user = _user("roster_a", "a@example.com")
    repository.put_user_and_change(user, _change("create_a", "create", "roster_a"))
    old = client.data["monitor_users"]["roster_a"]
    old.update(role="本社MR", label_ids=["orphaned"])
    revision = revision_text(old["updated_at"])
    updated = {**old, "role": "本部メンバー", "updated_at": datetime(2026, 8, 25, tzinfo=timezone.utc)}
    stored = repository.put_user_and_change(
        updated, _change("correct_role", "update", "roster_a"), expected_updated_at=revision,
    )
    assert (stored["role"], stored["label_ids"]) == ("本部メンバー", ["orphaned"])
    client.data["monitor_labels"] = {"inactive": {"label_id": "inactive", "is_active": False}}
    for label in ("missing", "inactive"):
        with pytest.raises(ManagementError, match="inactive labels"):
            repository.put_user_and_change(
                {**updated, "label_ids": ["orphaned", label]}, _change("bad_label", "update", "roster_a"),
                expected_updated_at=revision_text(updated["updated_at"]),
            )
    with pytest.raises(ManagementError, match="conflict"):
        repository.put_user_and_change(
            {**user, "label_ids": []}, _change("stale", "update", "roster_a"), expected_updated_at=revision,
        )
    assert client.data["monitor_users"]["roster_a"]["label_ids"] == ["orphaned"]
    assert set(client.data["monitor_admin_changes"]) == {"create_a", "correct_role"}


def test_user_claims_and_audit_are_written_in_the_same_transaction() -> None:
    repository, client = _repository()
    payload = _user("roster_a", "a@example.com", "subject_a")

    repository.put_user_and_change(
        payload,
        _change("change_a", "create", "roster_a"),
    )

    assert client.data["monitor_users"]["roster_a"]["email"] == "a@example.com"
    assert client.data["monitor_admin_changes"]["change_a"]["target_id"] == "roster_a"
    claims = list(client.data["monitor_unique_claims"].values())
    assert {(item["claim_type"], item["target_id"]) for item in claims} == {
        ("email", "roster_a"),
        ("user_id", "roster_a"),
        ("analytics_owner", "roster_a"),
        ("analytics_number", "roster_a"),
    }


def test_legacy_people_with_the_same_first_five_characters_register_once_in_batches():
    directory, client = _repository()
    keys = [f"roster_00000{index:015x}" for index in range(115)]
    codes = directory.ensure_analytics_numbers(keys)
    assert "00000" in codes.values() and len(set(codes.values())) == len(keys)
    assert all(len(code) == 5 for code in codes.values())
    claims = dict(client.data["monitor_unique_claims"])
    assert len(claims) == 2 * len(keys)
    restarted = UserDirectoryRepository(directory._settings, client=client)
    assert restarted.ensure_analytics_numbers(list(reversed(keys))) == codes
    assert client.data["monitor_unique_claims"] == claims


def test_archive_retains_claims_history_and_legacy_fields_and_hides_only_deleted() -> None:
    repository, client = _repository()
    user = _user("roster_a", "a@example.com", "subject_a")
    repository.put_user_and_change(user, _change("create_a", "create", "roster_a"))
    # Archive is permitted even when the profile needs repair; no unrelated
    # fields or historical collections may be replaced by this operation.
    client.data["monitor_users"]["roster_a"].update({"label_ids": ["missing-label"], "legacy_field": "retain"})
    client.data["chat_users"] = {"chat_a": {"history": ["retained"]}}
    inactive = {**_user("roster_b", "b@example.com"), "is_active": False}
    repository.put_user_and_change(inactive, _change("create_b", "create", "roster_b"))
    claims_before = dict(client.data["monitor_unique_claims"])
    audit = _change("delete_a", "delete", "roster_a")
    archived = repository.archive_user_and_change(
        "roster_a", audit, expected_updated_at=revision_text(user["updated_at"]),
    )
    assert archived["is_deleted"] is True and archived["is_active"] is False
    assert archived["legacy_field"] == "retain"
    assert archived["label_ids"] == ["missing-label"]
    assert archived["user_id"] == "subject_a"
    assert client.data["monitor_unique_claims"] == claims_before
    assert client.data["chat_users"] == {"chat_a": {"history": ["retained"]}}
    assert client.data["monitor_admin_changes"]["delete_a"] == audit
    assert [row["roster_id"] for row in repository.list_users()] == ["roster_b"]
    assert len(repository.list_users(include_deleted=True)) == 2
    assert repository.list_users(include_inactive=False, include_deleted=True) == []
    assert repository.find_user_by_email("A@EXAMPLE.COM")["is_deleted"] is True


def test_archive_cas_and_all_identity_writers_reject_deleted_user() -> None:
    repository, client = _repository()
    user = _user("roster_a", "a@example.com", "subject_a")
    repository.put_user_and_change(user, _change("create_a", "create", "roster_a"))
    with pytest.raises(ManagementError) as stale:
        repository.archive_user_and_change("roster_a", _change("stale", "delete", "roster_a"), expected_updated_at="stale")
    assert stale.value.code == "update_conflict"
    assert "stale" not in client.data["monitor_admin_changes"]
    assert "is_deleted" not in client.data["monitor_users"]["roster_a"]
    repository.archive_user_and_change("roster_a", _change("delete", "delete", "roster_a"), expected_updated_at=revision_text(user["updated_at"]))
    operations = (
        lambda: repository.put_user(user),
        lambda: repository.put_user_and_change(user, _change("update", "update", "roster_a"), expected_updated_at=revision_text(user["updated_at"])),
        lambda: repository.bind_user_identity("roster_a", chat_user_id="chat_a", user_id="subject_a", bound_at=user["updated_at"], change=_change("bind", "identity_bind", "roster_a")),
        lambda: repository.archive_user_and_change("roster_a", _change("again", "delete", "roster_a"), expected_updated_at=revision_text(user["updated_at"])),
    )
    for operation in operations:
        with pytest.raises(ManagementError) as deleted:
            operation()
        assert deleted.value.code == "user_deleted"
    assert set(client.data["monitor_admin_changes"]) == {"create_a", "delete"}
    with pytest.raises(ManagementError) as duplicate:
        repository.put_user_and_change(_user("roster_other", "a@example.com"), _change("duplicate", "create", "roster_other"))
    assert duplicate.value.code == "duplicate_email"


def test_user_document_keeps_only_the_canonical_directory_contract() -> None:
    repository, client = _repository()
    payload = _user("roster_a", "a@example.com", "subject_a")
    payload.update(
        {
            "user_key": "obsolete-key",
            "identity_keys": [{"user_key": "obsolete-key"}],
            "login_subject": "obsolete-subject",
            "global_scope_enabled": True,
            "department": "MR(HCS)",
            "team": "関西チーム",
        }
    )

    repository.put_user(payload)

    stored = client.data["monitor_users"]["roster_a"]
    assert stored["user_id"] == "subject_a"
    assert stored["team"] == "関西チーム"
    assert "user_key" not in stored
    assert "identity_keys" not in stored
    assert "login_subject" not in stored
    assert "global_scope_enabled" not in stored


def test_repository_read_preserves_firestore_document_id_for_roster_repair() -> None:
    repository, client = _repository()
    client.data.setdefault("monitor_users", {})["firestore_doc"] = {
        "name": "repair me",
        "email": "repair@example.com",
        "is_active": True,
    }

    payload = repository.get_user("firestore_doc")

    assert payload is not None
    assert payload["_document_id"] == "firestore_doc"
    assert "roster_id" not in payload


def test_find_user_by_email_normalizes_the_collection_and_rejects_ambiguity() -> None:
    repository, client = _repository()
    client.data.setdefault("monitor_users", {}).update(
        {
            "roster_a": _user("roster_a", " Same@Example.com "),
            "roster_b": _user("roster_b", "same@example.COM"),
        }
    )

    with pytest.raises(ManagementError) as captured:
        repository.find_user_by_email("same@example.com")

    assert captured.value.code == "duplicate_email"
    del client.data["monitor_users"]["roster_b"]
    match = repository.find_user_by_email(" SAME@example.com ")
    assert match is not None
    assert match["_document_id"] == "roster_a"


def test_label_read_preserves_document_id_without_persisting_internal_fields() -> None:
    repository, client = _repository()
    now = datetime(2026, 8, 24, tzinfo=timezone.utc)
    repository.put_label(
        {
            "label_id": "label_a",
            "name": "重点",
            "color": "#23d28f",
            "is_active": True,
            "usage_count": 99,
            "updated_at": now,
        }
    )

    payload = repository.get_label("label_a")

    assert payload is not None
    assert payload["_document_id"] == "label_a"
    stored = client.data["monitor_labels"]["label_a"]
    assert "_document_id" not in stored
    assert "usage_count" not in stored


def test_user_claim_rejects_a_second_roster_even_if_service_precheck_races() -> None:
    repository, _client = _repository()
    repository.put_user(_user("roster_a", "same@example.com", "subject_same"))

    with pytest.raises(ValueError, match="already exists"):
        repository.put_user(
            _user("roster_b", "same@example.com", "subject_same")
        )


def test_verified_user_id_claim_stays_reserved_after_email_change() -> None:
    repository, client = _repository()
    repository.put_user(_user("roster_a", "old@example.com", "subject_a"))
    repository.put_user(
        _user("roster_a", "new@example.com", "subject_a")
    )

    with pytest.raises(ValueError, match="already exists"):
        repository.put_user(
            _user("roster_b", "other@example.com", "subject_a")
        )
    user_id_claims = [
        value
        for value in client.data["monitor_unique_claims"].values()
        if value["claim_type"] == "user_id"
    ]
    assert len(user_id_claims) == 1
    assert {value["target_id"] for value in user_id_claims} == {"roster_a"}
    email_claims = [
        value
        for value in client.data["monitor_unique_claims"].values()
        if value["claim_type"] == "email"
    ]
    assert len(email_claims) == 1


def test_identity_binding_patches_only_identity_fields_and_preserves_a_racing_admin_edit() -> None:
    repository, client = _repository()
    original = _user("roster_a", "a@example.com")
    original["role"] = "本社MR"
    repository.put_user(original)

    racing_revision = datetime(2026, 8, 25, tzinfo=timezone.utc)
    client.data["monitor_users"]["roster_a"].update({
        "role": "コントラクトMR",
        "label_ids": ["label_new"],
        "updated_at": racing_revision,
        "updated_by": "admin@example.com",
    })
    bound_at = datetime(2026, 8, 25, 1, tzinfo=timezone.utc)
    result = repository.bind_user_identity(
        "roster_a",
        chat_user_id="chat_a",
        user_id="subject_a",
        bound_at=bound_at,
        change=_change("identity_change", "identity_bind", "roster_a"),
    )

    assert result["identity_replay_pending"] == result["identity_bound_at"]
    assert result["role"] == "コントラクトMR"
    assert result["label_ids"] == ["label_new"]
    stored = client.data["monitor_users"]["roster_a"]
    assert stored["role"] == "コントラクトMR"
    assert stored["label_ids"] == ["label_new"]
    assert stored["updated_at"] == bound_at
    assert stored["updated_by"] == "system@example.com"
    assert stored["chat_user_id"] == "chat_a"
    assert stored["user_id"] == "subject_a"
    assert client.data["monitor_admin_changes"]["identity_change"]["action"] == "identity_bind"


def test_stale_admin_update_after_identity_bind_conflicts_without_losing_identity_claims() -> None:
    repository, client = _repository()
    original = _user("roster_a", "a@example.com")
    repository.put_user(original)
    stale_admin_payload = {
        **original,
        "name": "stale admin edit",
        "updated_at": datetime(2026, 8, 25, 2, tzinfo=timezone.utc),
        "updated_by": "admin@example.com",
    }
    bound_at = datetime(2026, 8, 25, 1, tzinfo=timezone.utc)

    repository.bind_user_identity(
        "roster_a",
        chat_user_id="chat_a",
        user_id="subject_a",
        bound_at=bound_at,
        change=_change("identity_first", "identity_bind", "roster_a"),
    )

    with pytest.raises(ManagementError) as captured:
        repository.put_user_and_change(
            stale_admin_payload,
            _change("stale_admin", "update", "roster_a"),
            expected_updated_at=revision_text(original["updated_at"]),
        )

    assert captured.value.code == "update_conflict"
    stored = client.data["monitor_users"]["roster_a"]
    assert stored["name"] == "roster_a"
    assert stored["chat_user_id"] == "chat_a"
    assert stored["user_id"] == "subject_a"
    assert stored["updated_at"] == bound_at
    identity_claims = {
        (value["claim_type"], value["target_id"])
        for value in client.data["monitor_unique_claims"].values()
        if value["claim_type"] in {"chat_user_id", "user_id"}
    }
    assert identity_claims == {
        ("chat_user_id", "roster_a"),
        ("user_id", "roster_a"),
    }
    assert "stale_admin" not in client.data.get("monitor_admin_changes", {})


def test_admin_transaction_preserves_current_identity_and_rechecks_bound_email() -> None:
    repository, client = _repository()
    original = _user("roster_a", "a@example.com")
    repository.put_user(original)
    bound_at = datetime(2026, 8, 25, 1, tzinfo=timezone.utc)
    repository.bind_user_identity(
        "roster_a",
        chat_user_id="chat_a",
        user_id="subject_a",
        bound_at=bound_at,
        change=_change("identity_owner", "identity_bind", "roster_a"),
    )

    stale_identity_payload = {
        **original,
        "name": "safe admin edit",
        "updated_at": datetime(2026, 8, 25, 2, tzinfo=timezone.utc),
        "updated_by": "admin@example.com",
    }
    result = repository.put_user_and_change(
        stale_identity_payload,
        _change("safe_admin", "update", "roster_a"),
        expected_updated_at=revision_text(bound_at),
    )
    assert result["chat_user_id"] == "chat_a"
    assert result["user_id"] == "subject_a"

    bound_revision = result["updated_at"]
    with pytest.raises(ManagementError) as captured:
        repository.put_user_and_change(
            {
                **result,
                "email": "changed@example.com",
                "updated_at": datetime(2026, 8, 25, 3, tzinfo=timezone.utc),
            },
            _change("bound_email", "update", "roster_a"),
            expected_updated_at=revision_text(bound_revision),
        )

    assert captured.value.code == "bound_email"
    stored = client.data["monitor_users"]["roster_a"]
    assert stored["email"] == "a@example.com"
    assert stored["chat_user_id"] == "chat_a"
    assert stored["user_id"] == "subject_a"
    assert "bound_email" not in client.data.get("monitor_admin_changes", {})


def test_identity_binding_rejects_a_legacy_duplicate_even_without_a_claim_document() -> None:
    repository, client = _repository()
    repository.put_user(_user("roster_a", "a@example.com"))
    legacy = _user("roster_legacy", "legacy@example.com", "subject_legacy")
    legacy["chat_user_id"] = "chat_legacy"
    client.data.setdefault("monitor_users", {})["roster_legacy"] = legacy

    with pytest.raises(ManagementError) as captured:
        repository.bind_user_identity(
            "roster_a",
            chat_user_id="chat_legacy",
            user_id="subject_new",
            bound_at=datetime(2026, 8, 25, tzinfo=timezone.utc),
            change=_change("identity_duplicate", "identity_bind", "roster_a"),
        )

    assert captured.value.code == "duplicate_identity"
    assert client.data["monitor_users"]["roster_a"]["chat_user_id"] == ""
    assert "identity_duplicate" not in client.data.get("monitor_admin_changes", {})


def test_user_update_revision_is_checked_inside_transaction() -> None:
    repository, client = _repository()
    current = _user("roster_a", "a@example.com")
    repository.put_user_and_change(
        current,
        _change("change_create", "create", "roster_a"),
    )
    changed = {**current, "name": "updated", "updated_at": datetime(2026, 8, 25, tzinfo=timezone.utc)}

    with pytest.raises(ManagementError) as captured:
        repository.put_user_and_change(
            changed,
            _change("change_stale", "update", "roster_a"),
            expected_updated_at="stale-revision",
        )
    assert captured.value.code == "update_conflict"
    assert client.data["monitor_users"]["roster_a"]["name"] == "roster_a"
    assert "change_stale" not in client.data.get("monitor_admin_changes", {})

    repository.put_user_and_change(
        changed,
        _change("change_current", "update", "roster_a"),
        expected_updated_at=revision_text(current["updated_at"]),
    )
    assert client.data["monitor_users"]["roster_a"]["name"] == "updated"


def test_label_name_claim_is_normalized_and_in_use_delete_is_atomic() -> None:
    repository, client = _repository()
    now = datetime(2026, 8, 24, tzinfo=timezone.utc)
    repository.put_label(
        {
            "label_id": "label_a",
            "name": "ABC",
            "is_active": True,
            "updated_at": now,
        }
    )
    with pytest.raises(ValueError, match="label name already exists"):
        repository.put_label(
            {
                "label_id": "label_b",
                "name": "abc",
                "is_active": True,
                "updated_at": now,
            }
        )

    repository.put_user(
        _user("roster_a", "a@example.com", "subject_a", label_ids=["label_a"])
    )
    with pytest.raises(ValueError, match="label is in use"):
        repository.delete_label_and_change(
            "label_a",
            {
                "change_id": "change_delete",
                "action": "delete",
                "target_type": "label",
                "target_id": "label_a",
                "updated_at": now,
            },
            expected_updated_at=revision_text(now),
        )
    assert "label_a" in client.data["monitor_labels"]
    assert "change_delete" not in client.data.get("monitor_admin_changes", {})


def test_label_revision_is_rechecked_inside_update_and_delete_transactions() -> None:
    repository, client = _repository()
    now = datetime(2026, 8, 24, tzinfo=timezone.utc)
    label = {
        "label_id": "label_a",
        "name": "初期",
        "is_active": True,
        "updated_at": now,
    }
    repository.put_label(label)
    changed = {**label, "name": "更新", "updated_at": datetime(2026, 8, 25, tzinfo=timezone.utc)}

    with pytest.raises(ManagementError) as captured:
        repository.put_label_and_change(
            changed,
            {**_change("label_change", "update", "label_a"), "target_type": "label"},
            expected_updated_at="stale",
        )
    assert captured.value.code == "update_conflict"
    assert client.data["monitor_labels"]["label_a"]["name"] == "初期"

    repository.put_label_and_change(
        changed,
        {**_change("label_change_current", "update", "label_a"), "target_type": "label"},
        expected_updated_at=revision_text(now),
    )
    with pytest.raises(ManagementError) as captured:
        repository.delete_label_and_change(
            "label_a",
            {**_change("label_delete_stale", "delete", "label_a"), "target_type": "label"},
            expected_updated_at=revision_text(now),
        )
    assert captured.value.code == "update_conflict"
    assert "label_a" in client.data["monitor_labels"]


def test_real_directory_replay_generation_and_cursor_survive_roster_edits_and_stale_ack():
    from datetime import timedelta
    from app.domain.management_errors import revision_text
    from app.jobs.person_replay import generation_for

    repository, _ = _repository()
    base = _user("r1", "prior@example.com")
    stored = repository.put_user_and_change(base, _change("one", "create", "r1"))
    first = generation_for(stored)
    receipt = {"generation": first, "state": "completed", "through": first}
    assert repository.acknowledge_replay("r1", "chat", first, None, receipt)
    assert not repository.acknowledge_replay("r1", "chat", first, None, receipt)
    when = base["updated_at"] + timedelta(days=3)
    renamed = repository.put_user_and_change(
        {**stored, "email": "correct@example.com", "updated_at": when}, _change("two", "update", "r1"),
        expected_updated_at=revision_text(base["updated_at"]))
    assert generation_for(renamed) != first
    assert not repository.acknowledge_replay("r1", "news", first, None, receipt)
    bound = repository.bind_user_identity("r1", chat_user_id="bound-root", user_id="stable-subject",
        bound_at=when + timedelta(hours=5), change=_change("three", "bind", "r1"))
    generation = generation_for(bound)
    assert generation != generation_for(renamed)
    done = {"generation": generation, "state": "completed", "through": generation}
    assert repository.acknowledge_replay("r1", "chat", generation, None, done)
    assert repository.get_user("r1")["identity_replay_pending"]
    assert repository.acknowledge_replay("r1", "news", generation, None, done)
    assert repository.get_user("r1")["identity_replay_pending"] is None
    assert generation_for(repository.get_user("r1")) == generation
