from collections import Counter

import pytest

from app.domain.message_modes import resolve_message_mode
from app.domain.production_chat import accepts_lcs_conversation, conversation_space
from app.jobs.backfill_roster_history import missing_rows
from app.jobs.rebuild_history import TelemetryIndex, compile_conversation_history
from app.settings import Settings


STAMP = "2026-08-20T01:00:00Z"
LATER = "2026-08-20T01:01:00Z"


def input_message(**changes):
    return {"id": "input", "role": "user", "turnId": "turn", "timestamp": STAMP, **changes}


def receipt(**changes):
    return {"userMessageId": "input", "assistantMessageId": "answer", "requestId": "q1", "attemptId": "a1",
            "conversationId": "conversation", "turnId": "turn", "requestAcceptedAt": STAMP, "mode": "internal", **changes}


def resolve(question, *receipts):
    return resolve_message_mode(question, conversation_id="conversation", attempts=receipts)


def test_original_mode_does_not_come_from_regeneration_or_other_sources():
    question = input_message()
    assert resolve(question, receipt()).status == "recovered"
    retry = receipt(requestAcceptedAt=LATER, mode="websearch")
    for invalid in (retry, receipt(preAdmission=True), receipt(conversationId="elsewhere"), receipt(turnId="other"),
                    receipt(userMessageId="other"), receipt(mode="not_supported")):
        assert resolve(question, invalid).status == "missing"
    assert resolve(question, receipt(), retry).value == "internal"
    assert resolve(question, receipt(), receipt(mode="websearch")).status == "conflicting"
    assert resolve(input_message(modeAtSend="unknown-value")).status == "invalid"
    assert resolve(input_message(modeAtSend="standard")).value == "standard"


def test_receipts_count_accepted_retries_separately_without_rewriting_user_mode():
    issues = Counter()
    questions, answers = compile_conversation_history(roster_id="member", user_id="sub", conversation_id="conversation",
        conversation={"spaceId": "lcs"}, messages=[input_message()], telemetry=TelemetryIndex(), timezone_name="Asia/Tokyo",
        attempts=[receipt(), receipt(assistantMessageId="retry", attemptId="a2", requestId="q2",
                                     mode="websearch", requestAcceptedAt=LATER),
                  receipt(assistantMessageId="pre", preAdmission=True, requestId="pre")], issues=issues)
    assert not issues and not answers
    assert [(q["request_id"], q["user_message_id"], q["message_id"], q["mode"], q["space_id"]) for q in questions] == [
        ("q1", "input", "answer", "internal", "lcs"), ("q2", "input", "retry", "websearch", "lcs")]
    assert [q["is_followup"] for q in questions] == [False, True]
    assert missing_rows("questions", questions, questions) == []


def test_accepted_terminal_failure_is_measured_without_an_assistant_message():
    questions, answers = compile_conversation_history(
        roster_id="member", user_id="sub", conversation_id="conversation", conversation={"spaceId": "lcs"},
        messages=[input_message()], telemetry=TelemetryIndex(), timezone_name="Asia/Tokyo",
        attempts=[receipt(state="failed", finishedAt=LATER, failureCode="attempt_lease_expired")],
    )
    assert len(questions) == len(answers) == 1
    assert answers[0]["complete_delivery"] is False and answers[0]["measurement_available"] is True
    assert answers[0]["measurement_profile"] == "terminal_outcome"
    assert answers[0]["message_persisted"] is None and answers[0]["total_latency_ms"] is None


def test_untagged_firestore_history_has_no_revision_provenance():
    assert conversation_space({"createdAt": STAMP}) == "unattributed"
    assert conversation_space({"createdAt": STAMP, "updatedAt": LATER}) == "unattributed"
    assert conversation_space({"updatedAt": STAMP}) == "unattributed"
    for source in ({"space_id": "misw"}, {"spaceId": "future"}, {"space_id": "lcs", "spaceId": "misw"}):
        assert not accepts_lcs_conversation(source)
    with pytest.raises(ValueError):
        Settings(monitor_firestore_database="other-database")


def test_unlinked_adjacent_answer_cannot_supply_question_mode():
    question = input_message()
    assistant = {"id": "ans", "role": "assistant", "timestamp": LATER, "turnId": "other", "modeAtSend": "websearch"}
    questions, _ = compile_conversation_history(roster_id="r", user_id="s", conversation_id="conversation",
        conversation={}, messages=[question, assistant], telemetry=TelemetryIndex(), timezone_name="Asia/Tokyo")
    assert questions[0]["mode"] == "unknown"


def test_two_verified_spaces_keep_identical_request_conversation_and_citation_ids_distinct():
    from app.jobs.project_firestore import project_citations, project_conversation
    from app.domain.production_chat import production_roots, scoped_id

    settings = Settings(monitor_misw_chat_collection="misw_chat_users", monitor_misw_source_evidence="verified-sample-receipt")
    assert production_roots(settings) == {"lcs": "chat_users", "misw": "misw_chat_users"}
    assert production_roots(Settings()) == {"lcs": "chat_users"}
    context = dict(roster_id="same-person", user_id="same-subject", conversation_id="same-chat", timezone_name="Asia/Tokyo")
    messages = [input_message(), {"id": "answer", "role": "assistant", "turnId": "turn", "status": "done",
                                 "timestamp": LATER, "requestId": "q1", "grounded": {"citations": [{"citation_id": "doc"}]}}]
    facts = {}
    for space in production_roots(settings):
        source = {"spaceId": space, "updatedAt": LATER}
        questions, answers = compile_conversation_history(**context, conversation=source, messages=messages,
            attempts=[receipt()], telemetry=TelemetryIndex())
        convo = project_conversation(**context, conversation=source, messages=messages)
        citation = project_citations(**context, space_id=space, messages=messages)[0]
        assert citation["answer_event_id"] == answers[0]["event_id"]
        assert answers[0]["request_id"] == questions[0]["request_id"] == scoped_id("q1", space)
        facts[space] = [questions[0], answers[0], convo, citation]
        assert all(row["space_id"] == space for row in facts[space])
    for i, family in enumerate(("questions", "answers", "conversations", "citations")):
        first, second = facts["lcs"][i], facts["misw"][i]
        assert first["event_id"] != second["event_id"]
        assert missing_rows(family, [first, second], [first]) == [second]
        assert not missing_rows(family, [first, second], [first, second])
    assert scoped_id("misw:q1", "lcs") != scoped_id("q1", "misw")


def test_other_space_looks_up_a_different_verified_root_without_disclosing_a_conflict():
    from types import SimpleNamespace
    from app.domain.production_chat import resolve_root

    user = {"chat_user_id": "original-root", "email": "member@example.com", "user_id": "subject"}
    class Collection:
        def __init__(self, data):
            self.data = data

        def document(self, key):
            return SimpleNamespace(get=lambda **_kwargs: SimpleNamespace(exists=False))

        def where(self, *, filter):
            assert (filter.field_path, filter.value) in (("subject", user["user_id"]), ("identityVerified", True))
            return self

        def limit(self, count):
            assert count == 2
            return self

        def stream(self, **_kwargs):
            return [SimpleNamespace(to_dict=lambda record=record: record, reference="second-root") for record in self.data]

    data = {"userEmail": user["email"], "identityVerified": True, "subject": "subject"}
    assert resolve_root(Collection([data]), user, alternate=True) == ("ready", "second-root")
    for candidates in ([{**data, "userEmail": "other@example.com"}], [data, data]):
        assert resolve_root(Collection(candidates), user, alternate=True) == ("identity_conflict", None)
    assert resolve_root(Collection([]), user, alternate=True) == ("source_pending", None)


def test_misw_enablement_requires_both_a_separate_production_root_and_evidence():
    for values in (dict(monitor_misw_chat_collection="misw_chat_users"),
                   dict(monitor_misw_source_evidence="receipt"),
                   dict(monitor_misw_chat_collection="chat_users", monitor_misw_source_evidence="receipt"),
                   dict(monitor_misw_chat_collection="test_chats", monitor_misw_source_evidence="receipt")):
        with pytest.raises(ValueError):
            Settings(**values)


class _Documents:
    def __init__(self, docs=()):
        self.docs = list(docs)

    def document(self, key):
        node = next((doc for doc in self.docs if doc.id == key), _Node(key, exists=False))
        node.parent = self
        return node

    def where(self, *, filter):
        if filter.op_string == "==":
            return _Documents(d for d in self.docs if d.data.get(filter.field_path) == filter.value)
        return _Documents(d for d in self.docs if d.data.get(filter.field_path) in filter.value)

    def select(self, fields):
        return _Documents(_Node(d.id, {k: v for k, v in d.data.items() if k in fields}) for d in self.docs)

    def order_by(self, *_args, **_kwargs):
        return self

    def limit(self, size):
        return _Documents(self.docs[:size])

    def stream(self, **_kwargs):
        return self.docs


class _Node:
    def __init__(self, key, data=None, *, exists=True, children=None):
        self.id = key
        self.data = data or {}
        self.children = children or {}
        self.reference = self
        self.exists = exists

    def transaction(self, *, read_only):
        assert read_only
        return None

    def get_all(self, refs, **_kwargs):
        return refs

    def collection(self, name):
        collection = self.children.get(name, _Documents())
        collection.id, collection.parent = name, self
        return collection

    @property
    def path(self):
        if not hasattr(self, "parent"):
            return self.id
        return f"{self.parent.parent.path}/{self.parent.id}/{self.id}"

    def get(self, **_kwargs):
        return self

    def to_dict(self):
        return dict(self.data)


class _MetadataGroup:
    """In-memory Firestore transport for owner-scoped document-name range queries."""
    def __init__(self, collection):
        self.collection = collection

    def select(self, fields):
        assert "content" not in fields
        self.fields = fields
        return self

    def where(self, *, filter):
        self.ranges = []
        for branch in filter.filters:
            lower, upper = branch.filters
            assert (lower.field_path, lower.op_string, upper.field_path, upper.op_string) == (
                "__name__", ">", "__name__", "<")
            self.ranges.append((lower.value.path.split("/"), upper.value.path.split("/")))
        return self

    def stream(self, *, transaction):
        from types import SimpleNamespace

        conversations = self.collection.parent.collection("conversations")
        for conversation in conversations.docs:
            children = conversations.document(conversation.id).collection(self.collection.id)
            for child in children.docs:
                reference = children.document(child.id)
                if any(low < reference.path.split("/") < high for low, high in self.ranges):
                    data = {k: v for k, v in child.data.items() if k in self.fields}
                    yield SimpleNamespace(id=child.id, reference=reference, to_dict=lambda data=data: data)


def test_production_trace_reads_only_selected_verified_root_and_rejects_missing_misw_tags(monkeypatch):
    monkeypatch.setattr("app.repositories.conversation_history.firestore.transactional", lambda run: run)
    monkeypatch.setattr("app.repositories.conversation_history.CollectionGroup", _MetadataGroup)
    from fastapi.testclient import TestClient
    from app.dependencies import get_conversation_history_repository, get_user_directory_repository
    from person_number_fixtures import TestNumberDirectory, expected_number
    from app.main import app
    from app.repositories.conversation_history import ConversationHistoryRepository
    from app.settings import get_settings

    config = Settings(monitor_misw_chat_collection="misw_chat_users", monitor_misw_source_evidence="different-key/conversations/shared",
                      monitor_allow_unverified_local=True, monitor_admin_allowlist="operator@example.com")
    user = {"roster_id": "member", "email": "member@example.com", "user_id": "sub", "chat_user_id": "lcs-key",
            "department": "MR(DM)", "role": "社員MR", "is_active": True}
    def owner(key, space):
        mode = "internal" if space == "lcs" else "websearch"
        messages = _Documents([_Node("m", {"role": "user", "timestamp": STAMP, "content": space, "modeAtSend": mode})])
        chat = _Node("shared", {"spaceId": space, "messageCount": 1, "updatedAt": STAMP}, children={"messages": messages})
        chats = _Documents([chat, _Node("old", {"updatedAt": STAMP})])
        return _Node(key, {"identityVerified": True, "subject": "sub", "userEmail": user["email"]}, children={"conversations": chats})
    client = _Node("client", children={"chat_users": _Documents([owner("lcs-key", "lcs")]),
                                       "misw_chat_users": _Documents([owner("different-key", "misw")])})
    repository = ConversationHistoryRepository(config, client=client)
    app.dependency_overrides[get_settings] = lambda: config
    app.dependency_overrides[get_conversation_history_repository] = lambda: repository
    numbers = TestNumberDirectory()
    numbers.list_users = lambda **_kw: [user]
    app.dependency_overrides[get_user_directory_repository] = lambda: numbers
    try:
        endpoint = TestClient(app)
        headers = {"x-monitor-admin-email": "operator@example.com"}
        public_id = expected_number(user["roster_id"])
        assert endpoint.get("/api/trace/conversations", params={"roster_id": user["roster_id"]}, headers=headers).status_code == 404
        for space in ("lcs", "misw"):
            args = {"space": space, "roster_id": public_id}
            listing = endpoint.get("/api/trace/conversations", params=args, headers=headers)
            assert listing.status_code == 200, listing.text
            assert listing.json()["sourceWarnings"] == [{"code": "invalid_message_count" if space == "lcs" else "space_mismatch", "count": 1}]
            rows = listing.json()["conversations"]
            assert [row["conversationId"] for row in rows] == (["shared", "old"] if space == "lcs" else ["shared"])
            assert rows[0]["modes"] == (["internal"] if space == "lcs" else ["websearch"])
            messages = endpoint.get("/api/trace/messages", params={**args, "conversation_id": "shared"}, headers=headers)
            assert messages.json()["messages"][0]["content"] == space
        blocked = endpoint.get("/api/trace/messages", params={"space": "misw", "roster_id": public_id, "conversation_id": "old"}, headers=headers)
        assert blocked.status_code == 422
        app.dependency_overrides[get_conversation_history_repository] = lambda: ConversationHistoryRepository(Settings(), client=client)
        pending = endpoint.get("/api/trace/conversations", params={"space": "misw", "roster_id": public_id}, headers=headers)
        assert pending.json()["status"] == "source_pending"
    finally:
        app.dependency_overrides.clear()


def test_historical_mode_repair_is_read_only_at_preview_and_idempotent_on_approved_evidence():
    from app.jobs.repair_message_modes import preview, repair_in_transaction

    user = {"chat_user_id": "root", "user_id": "sub", "email": "x@example.com", "roster_id": "r"}
    source = _Node("input", input_message())
    accepted = _Node("answer", receipt())
    chat = _Node("conversation", {"spaceId": "lcs"}, children={"messages": _Documents([source]),
                 "message_attempts": _Documents([accepted])})
    root = _Node("root", {"subject": "sub", "userEmail": user["email"], "identityVerified": True},
                 children={"conversations": _Documents([chat])})
    config = Settings()
    plan = preview(_Node("client", children={"chat_users": _Documents([root])}), config, [user])
    assert plan["counts"] == {"recovered": 1}
    assert "modeAtSend" not in source.data
    class Writer:
        def update(self, node, update):
            node.data.update(update)
    row = plan["repairs"][0]
    assert repair_in_transaction(Writer(), root, user, row, "lcs") == "applied"
    assert repair_in_transaction(Writer(), root, user, row, "lcs") == "already_applied"
    accepted.data["mode"] = "websearch"
    with pytest.raises(ValueError, match="evidence changed"):
        repair_in_transaction(Writer(), root, user, row, "lcs")


def test_bad_production_sample_never_opens_misw_or_blocks_lcs():
    from app.domain.production_chat import confirmed_source_settings, production_roots

    client = _Node("client", children={"misw_chat_users": _Documents([_Node("root", {
        "subject": "subject", "identityVerified": True, "userEmail": "member@example.com"},
        children={"conversations": _Documents([_Node("wrong", {"spaceId": "lcs"})])})])})
    for receipt in ("an-operator-note", "root/conversations/missing", "root/conversations/wrong"):
        settings = Settings(monitor_misw_chat_collection="misw_chat_users", monitor_misw_source_evidence=receipt)
        assert production_roots(confirmed_source_settings(settings, client)) == {"lcs": "chat_users"}
