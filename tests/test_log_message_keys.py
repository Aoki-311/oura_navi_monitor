from app.domain.log_message_keys import request_message_keys


def test_log_message_keys_require_the_same_request_turn_and_visible_version():
    headers = [
        {"id": "q", "role": "user", "turnId": "t", "requestId": "first"},
        {"id": "old", "role": "assistant", "turnId": "t", "requestId": "first"},
        {"id": "new", "role": "assistant", "turnId": "t", "grounded": {"requestId": "retry"}},
        {"id": "other", "role": "user", "turnId": "other", "requestId": "wrong"},
    ]
    events = [{"request_id": r, "turn_id": "t", "event_message_id": key} for r, key in (
        ("first", "old"), ("retry", "new"), ("wrong", "new"), ("older", "old"),
    )]
    receipt = {"attemptId": "a", "turnId": "t", "requestId": "retry", "userMessageId": "q",
               "assistantMessageId": "new", "conversationId": "c"}
    options = dict(space="lcs", conversation_id="c", visible={"q", "new", "other"},
                   turns={"t": {"acceptedUserMessageId": "q", "acceptedAssistantMessageId": "new"}})
    assert request_message_keys(events, headers, [receipt], **options) == [
        {"user": "q"}, {"user": "q", "assistant": "new"}, {}, {},
    ]
    assert request_message_keys(events[1:2], headers, [receipt, receipt], **options) == [{}]


def test_explicit_historical_message_ids_and_missing_or_conflicting_headers():
    headers = [
        {"id": "q", "role": "user"}, {"id": "a", "role": "assistant"},
        {"id": "conflict", "role": "assistant", "requestId": "one", "grounded": {"requestId": "two"}},
    ]
    options = dict(space="lcs", conversation_id="c", visible={"q", "a", "conflict"}, turns={})
    events = [{"request_id": "history:key", "user_message_id": "q", "event_message_id": "a"},
              {"request_id": "none", "event_message_id": "conflict"}, {"request_id": "unknown"}]
    assert request_message_keys(events, headers, [], **options) == [{"user": "q", "assistant": "a"}, {}, {}]


def test_malformed_and_ambiguous_receipts_cannot_bind_a_body_or_stop_another_row():
    headers = [{"id": "q", "role": "user", "requestId": {}},
               {"id": "a", "role": "assistant", "requestId": "ok"}]
    receipts = [{"requestId": "invalid", "attemptId": [], "turnId": {}, "conversationId": "c",
                 "userMessageId": {}, "assistantMessageId": []}]
    events = [{"request_id": "invalid", "event_message_id": []}, {"request_id": "ok"}]
    assert request_message_keys(events, headers, receipts, space="lcs", conversation_id="c",
                                visible={"q", "a"}, turns={}) == [{}, {"assistant": "a"}]


def test_reserved_request_prefixes_match_the_publisher_encoding_without_aliases():
    headers = [{"id": "a", "role": "assistant", "requestId": "x"},
               {"id": "b", "role": "assistant", "requestId": "misw:x"},
               {"id": "c", "role": "assistant", "requestId": "lcs:misw:x"}]
    options = dict(conversation_id="c", visible={"a", "b", "c"}, turns={})
    misw = [{"request_id": key} for key in ("misw:x", "misw:misw:x", "misw:lcs:misw:x", "x")]
    assert request_message_keys(misw, headers, [], space="misw", **options) == [
        {"assistant": "a"}, {"assistant": "b"}, {"assistant": "c"}, {},
    ]
    lcs = [{"request_id": key} for key in ("x", "lcs:misw:x", "lcs:lcs:misw:x", "misw:x")]
    assert request_message_keys(lcs, headers, [], space="lcs", **options) == [
        {"assistant": "a"}, {"assistant": "b"}, {"assistant": "c"}, {},
    ]
