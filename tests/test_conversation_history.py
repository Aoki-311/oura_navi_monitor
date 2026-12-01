from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.repositories.conversation_history import ConversationHistoryRepository


class _Document:
    def __init__(self, document_id: str, payload: dict, *, messages=None, turns=None, tombstones=None, attempts=None) -> None:
        self.id = document_id
        self._payload = dict(payload)
        self._children = {"messages": messages or [], "turns": turns or [],
                          "message_tombstones": tombstones or [], "message_attempts": attempts or []}
        self.exists = True

    def to_dict(self):
        return dict(self._payload)

    def get(self, **kwargs):
        return self

    def collection(self, name: str):
        return _MessageQuery(self._children[name])


class _MissingDocument(_Document):
    def __init__(self, document_id: str) -> None:
        super().__init__(document_id, {})
        self.exists = False


class _MessageQuery:
    def __init__(self, documents, *, start=0, limit_count=None) -> None:
        self._documents = list(documents)
        self._start = start
        self._limit = limit_count

    def order_by(self, *_args, **_kwargs):
        return self

    def start_after(self, document):
        index = next(
            index for index, item in enumerate(self._documents) if item.id == document.id
        )
        return _MessageQuery(self._documents, start=index + 1, limit_count=self._limit)

    def limit(self, count):
        return _MessageQuery(self._documents, start=self._start, limit_count=count)

    def select(self, fields):
        return _MessageQuery([_Document(doc.id, {k: v for k, v in doc.to_dict().items() if k in fields})
                              for doc in self._documents])

    def where(self, *, filter):
        return _MessageQuery([doc for doc in self._documents if doc.to_dict().get(filter.field_path) in filter.value])

    def stream(self, **kwargs):
        rows = self._documents[self._start :]
        return rows[: self._limit] if self._limit is not None else rows

    def document(self, document_id):
        return next(
            (item for item in self._documents if item.id == document_id),
            _MissingDocument(document_id),
        )


class _ConversationQuery:
    def __init__(self, documents, *, limit_count=None) -> None:
        self._documents = list(documents)
        self._limit = limit_count

    def order_by(self, *_args, **_kwargs):
        return self

    def limit(self, count):
        return _ConversationQuery(self._documents, limit_count=count)

    def stream(self):
        return self._documents[: self._limit] if self._limit is not None else self._documents

    def document(self, document_id):
        return next(
            (item for item in self._documents if item.id == document_id),
            _MissingDocument(document_id),
        )


class _RootDocument:
    def __init__(self, conversations) -> None:
        self._conversations = conversations

    def collection(self, name: str):
        assert name == "conversations"
        return _ConversationQuery(self._conversations)


class _RootCollection:
    def __init__(self, conversations) -> None:
        self._conversations = conversations

    def document(self, _document_id: str):
        return _RootDocument(self._conversations)


@pytest.fixture(autouse=True)
def local_transactions(monkeypatch):
    monkeypatch.setattr("app.repositories.conversation_history.firestore.transactional", lambda run: run)


def _repository(conversations):
    repository = ConversationHistoryRepository.__new__(ConversationHistoryRepository)
    repository._client = SimpleNamespace(transaction=lambda *, read_only: None,
                                         get_all=lambda refs, **kwargs: list(reversed(refs)))
    repository._timezone = ZoneInfo("Asia/Tokyo")
    repository._root = lambda: _RootCollection(conversations)
    return repository


def test_visible_conversations_with_invalid_counts_remain_accessible() -> None:
    repository = _repository(
        [
            _Document(
                "visible",
                {
                    "title": "確認",
                    "messageCount": 2,
                    "updatedAt": datetime(2026, 8, 24, tzinfo=timezone.utc),
                },
            ),
            _Document("hidden", {"visibility": "hidden", "messageCount": 9}),
            _Document("broken", {"messageCount": "not-a-count"}),
        ]
    )

    rows = repository.list_conversations(chat_user_id="chat-1", limit=200)

    assert [row["conversationId"] for row in rows] == ["visible", "broken"]
    assert rows[1]["messageCount"] is None
    assert rows[0]["updatedAtJst"] == "2026-08-24 09:00:00"


def test_message_cursor_is_server_bounded_and_unknown_roles_do_not_break_the_page() -> None:
    messages = [
        _Document("m1", {"role": "user", "timestamp": "2026-08-24T00:00:00Z", "content": "質問"}),
        _Document("m2", {"role": "system", "timestamp": "2026-08-24T00:00:01Z", "content": "内部"}),
        _Document("m3", {"role": "assistant", "timestamp": "2026-08-24T00:00:02Z", "content": "回答"}),
    ]
    repository = _repository(
        [_Document("conversation-1", {"visibility": "active"}, messages=messages)]
    )

    first = repository.list_messages(
        chat_user_id="chat-1",
        conversation_id="conversation-1",
        limit=1,
    )
    assert [row["messageId"] for row in first["messages"]] == ["m1"]
    assert first["page"]["nextCursor"]

    second = repository.list_messages(
        chat_user_id="chat-1",
        conversation_id="conversation-1",
        limit=1,
        cursor=first["page"]["nextCursor"],
    )
    assert [row["messageId"] for row in second["messages"]] == ["m3"]
    assert second["page"]["nextCursor"] == ""


def test_hidden_or_unknown_conversation_and_invalid_cursor_are_rejected() -> None:
    repository = _repository(
        [_Document("hidden", {"visibility": "hidden"}, messages=[])]
    )

    with pytest.raises(ValueError, match="conversation not found"):
        repository.list_messages(
            chat_user_id="chat-1", conversation_id="hidden"
        )
    with pytest.raises(ValueError, match="conversation not found"):
        repository.list_messages(
            chat_user_id="chat-1", conversation_id="missing"
        )

    visible = _repository(
        [_Document("visible", {"visibility": "active"}, messages=[])]
    )
    with pytest.raises(ValueError, match="invalid message cursor"):
        visible.list_messages(
            chat_user_id="chat-1",
            conversation_id="visible",
            cursor="not-base64!",
        )


def test_conversation_cursor_scans_hidden_rows_and_resumes_with_retained_sort_key():
    visible = lambda name: _Document(name, {"messageCount": 1, "updatedAt": "2026-08-24T00:00:00Z"})
    docs = [visible("z")] + [_Document(f"h{i}", {"visibility": "hidden"}) for i in range(202)] + [visible("b"), visible("a")]

    class Keyset(_MessageQuery):
        def start_after(self, position):
            position = position["__name__"] if isinstance(position, dict) else position
            index = next(i for i, doc in enumerate(self._documents) if doc.id == position.id)
            return Keyset(self._documents, start=index + 1)

    class Root(_RootDocument):
        def collection(self, name):
            return Keyset(docs)

    class Roots:
        def document(self, name):
            return Root(docs)

    repository = _repository([])
    repository._root = Roots
    first = repository.conversation_page(chat_user_id="employee", limit=2)
    assert [row["conversationId"] for row in first["conversations"]] == ["z", "b"]
    cursor = first["page"]["nextCursor"]
    assert cursor
    second = repository.conversation_page(chat_user_id="employee", limit=2, cursor=cursor)
    assert [row["conversationId"] for row in second["conversations"]] == ["a"]
    assert not second["page"]["nextCursor"]
    with pytest.raises(ValueError, match="cursor"):
        repository.conversation_page(chat_user_id="other", limit=2, cursor=cursor)


def test_current_branch_matches_frozen_lcs_history_after_edits_and_regeneration():
    dump = json.loads((Path(__file__).parent / "fixtures/lcs_e4e74d4_edit_and_retry.json").read_text())
    parent = dump["conversation"]
    turns = [_Document(key, turn) for key, turn in dump["turns"].items()]
    physical = [_Document(row["id"], row) for row in dump["messages"]]
    conversation = _Document(parent["id"], parent, turns=turns, messages=physical)
    repository = _repository([conversation])
    def page(**kwargs):
        return repository.list_messages(chat_user_id="employee", conversation_id=conversation.id, **kwargs)
    current = page()["messages"]
    assert len(physical) == 7
    assert [r["messageId"] for r in current] == dump["lcs_visible_ids"] == ["u-1e", "a-5"]
    assert [r["content"] for r in current] == ["Q1 edited", "A1 for edited Q1"]
    first = page(limit=1)
    cursor = first["page"]["nextCursor"]
    assert [r["messageId"] for r in first["messages"]] == ["u-1e"]
    last_page = page(cursor=cursor, limit=1)
    assert [r["messageId"] for r in last_page["messages"]] == ["a-5"]
    assert last_page["page"]["nextCursor"] == ""
    # A failed retry has no accepted message of its own.
    turns[0]._payload.update(latestUserMessageId="u-1", latestAssistantMessageId="failed-retry")
    assert page()["messages"] == current
    conversation._children["message_tombstones"] = [_Document("a-5", {})]
    assert page()["messages"] == []
    with pytest.raises(ValueError, match="更新"):
        page(cursor=cursor)


def test_current_selection_keeps_unanswered_turns_and_descendants_of_missing_ancestors():
    from app.domain.selected_turns import selected_message_ids

    headers = [
        {"id": "legacy", "role": "user"},
        {"id": "u", "role": "user", "turnId": "pending"},
        {"id": "failed", "role": "assistant", "status": "failed", "turnId": "pending"},
    ]
    turn = {"latestUserMessageId": "u", "latestAssistantMessageId": "failed",
            "sequence": 2, "parentAnchor": {"turn_id": "expired", "accepted_version": 1}}
    assert selected_message_ids(headers, {"pending": turn}) == ["legacy", "u"]


def test_export_matches_each_request_to_its_visible_messages_and_observes_tombstones():
    messages = [
        _Document("q", {"role": "user", "turnId": "t", "content": "共通の質問", "requestId": "first"}),
        _Document("a1", {"role": "assistant", "turnId": "t", "content": "旧回答", "requestId": "first"}),
        _Document("a2", {"role": "assistant", "turnId": "t", "content": "現在の回答", "requestId": "retry"}),
        _Document("unsafe", {"role": "assistant", "turnId": "t", "content": "別BU", "spaceId": "misw"}),
    ]
    turn = _Document("t", {"acceptedAssistantMessageId": "a2", "acceptedUserMessageId": "q", "sequence": 1})
    receipt = _Document("attempt", {"attemptId": "attempt", "turnId": "t", "requestId": "retry",
                                   "conversationId": "conversation", "userMessageId": "q", "assistantMessageId": "a2"})
    repository = _repository([_Document("conversation", {"attemptContractVersion": 1}, messages=messages,
                                        turns=[turn], attempts=[receipt], tombstones=[_Document("a1", {})])])
    repository._space = "lcs"
    rows = repository.log_texts(
        chat_user_id="source", conversation_id="conversation", columns=["questionText", "answerText"],
        events=[{"request_id": req, "turn_id": "t"} for req in ("first", "retry", "unknown")])
    assert rows == [{"questionText": "共通の質問"}, {"questionText": "共通の質問", "answerText": "現在の回答"}, {}]
    for cid in (".", "not/a/document", "expired"):
        assert repository.log_texts(chat_user_id="source", conversation_id=cid, columns=["questionText"],
                                    events=[{"request_id": "first"}]) == [{}]


def test_session_modes_only_use_visible_questions_from_the_selected_branch_and_source():
    dump = json.loads((Path(__file__).parent / "fixtures/lcs_e4e74d4_edit_and_retry.json").read_text())
    cid = dump["conversation"]["id"]
    messages = [(cid, row["id"], {**row, "modeAtSend": "websearch"}) for row in dump["messages"]]
    # The only currently visible input has no direct mode; recover its original accepted receipt.
    _, current_id, current = next(row for row in messages if row[1] == dump["lcs_visible_ids"][0])
    current.update(modeAtSend="", requestId="q-edited", attemptId="original")
    receipt = {"userMessageId": current_id, "turnId": current["turnId"], "conversationId": cid,
               "requestId": "q-edited", "attemptId": "original", "mode": "internal"}
    groups = {
        "messages": messages + [
            ("legacy", str(i), {"role": "user", "timestamp": i, "modeAtSend": "internal"}) for i in range(101)
        ] + [
            ("legacy", "last", {"role": "user", "timestamp": 101, "modeAtSend": "websearch"}),
            ("unknown", "u", {"role": "user", "timestamp": 101, "modeAtSend": "standard"}),
            ("unknown", "tombstoned", {"role": "user", "timestamp": 101, "modeAtSend": "internal"}),
            ("unknown", "wrong-space", {"role": "user", "timestamp": 101, "spaceId": "misw", "modeAtSend": "internal"}),
            ("unknown", "no-time", {"role": "user", "modeAtSend": "internal"}),
            ("unknown", "bot-only", {"role": "assistant", "timestamp": 101, "modeAtSend": "internal"}),
        ],
        "turns": [(cid, tid, data) for tid, data in dump["turns"].items()],
        "message_tombstones": [("unknown", "tombstoned", {})],
        "message_attempts": [(cid, "original", receipt),
                             (cid, "retry", {**receipt, "mode": "websearch", "attemptId": "retry"}),
                             (cid, "another-space", {**receipt, "mode": "websearch", "spaceId": "misw"})],
    }
    repo = _repository([])
    repo._space = "lcs"
    projected = []

    def metadata(_, ids, group, fields, _tx):
        projected.append(group)
        assert "content" not in fields
        return [(session, mid, {k: v for k, v in data.items() if k in fields})
                for session, mid, data in groups[group] if session in ids]

    repo._child_headers = metadata
    result = repo._page_modes(None, [cid, "legacy", "unknown"], {cid}, None)
    assert result == {cid: ["internal"], "legacy": ["internal", "websearch"], "unknown": []}
    assert len(projected) == 4
    groups["message_attempts"].append((cid, "conflicting", {**receipt, "mode": "websearch"}))
    assert repo._page_modes(None, [cid], {cid}, None)[cid] == []
