"""Use the submitted manifest's own receipt even when several imports share a store."""
from uuid import uuid4

import pytest
from requests import HTTPError, Response, Timeout

from app.domain.rag_versions import VersionConflict
from app.repositories import material_registration as registration
from test_material_catalog import LIB


class Storage:
    def __init__(self):
        self.files = {}
        self.markers = set()

    def _insert(self, name, mime, data, tags, generation):
        assert name.endswith("/") and data == b"" and generation == "0"
        status = 412 if name in self.markers else 200
        self.markers.add(name)
        return type("Response", (), {"status_code": status, "raise_for_status": lambda self: None})()

    def receipt(self, name):
        return self.files.get(name), "1" if name in self.files else "0"

    def save_receipt(self, name, value, generation, summary):
        if self.receipt(name)[1] != generation:
            return False
        self.files[name] = value
        return True


@pytest.fixture
def adapter(monkeypatch):
    index = registration.RegistrationIndex(LIB)
    index.http = object()
    storage = Storage()
    monkeypatch.setattr(registration, "MaterialStorage", lambda http, lib: storage)
    uri = f"gs://{LIB.bucket}/_monitor_uploads/v1/{LIB.bu}/{LIB.id}/owner/registrations/batch/hash/manifest.jsonl"
    return index, storage, uri, str(uuid4())


def test_attempt_persists_its_returned_operation_and_cannot_send_twice(adapter, monkeypatch):
    index, storage, uri, token = adapter
    operation = LIB.resource + "/branches/0/operations/import-42"
    requests = []

    def api(method, path, **kwargs):
        if method == "GET":
            assert path.endswith("/operations/import-42")
            return {"name": operation}
        requests.append(kwargs["json"])
        return {"name": operation}

    monkeypatch.setattr(index, "_api", api)
    index.prepare_submission(uri, token)
    assert index.submit_manifest(uri, attempt_token=token) == operation
    assert index.submission_state(uri, token) == "pending"
    with pytest.raises(VersionConflict, match="送信済み"):
        index.submit_manifest(uri, attempt_token=token)
    assert len(requests) == 1
    assert requests[0]["errorConfig"]["gcsPrefix"].endswith(f"/import-errors/{token}/")
    assert requests[0]["gcsSource"] == {"inputUris": [uri], "dataSchema": "document"}


def test_recovery_cancels_an_unsent_intent_before_any_late_sender_can_post(adapter):
    index, _, uri, token = adapter
    index.prepare_submission(uri, token)
    assert index.submission_state(uri, token) == "failed"
    with pytest.raises(VersionConflict, match="送信済み"):
        index.submit_manifest(uri, attempt_token=token)
    assert index.submission_state(uri, token) == "failed"


@pytest.mark.parametrize("after_commit", [False, True])
def test_lost_dispatch_write_can_only_be_recovered_by_same_unsent_call(adapter, monkeypatch, after_commit):
    index, storage, uri, token = adapter
    index.prepare_submission(uri, token)
    save, posts, dropped = storage.save_receipt, [], []
    operation = LIB.resource + "/branches/0/operations/one"

    def fail_once(path, value, generation, summary):
        if value.get("state") == "sending" and not dropped:
            dropped.append(value["sender"])
            if after_commit:
                assert save(path, value, generation, summary)
                # Even during the ambiguous call, a second caller cannot borrow its claim.
                with pytest.raises(VersionConflict):
                    index.submit_manifest(uri, attempt_token=token)
            raise Timeout()
        return save(path, value, generation, summary)

    def post(method, path, **kwargs):
        assert method == "POST"
        posts.append(path)
        return {"name": operation}

    monkeypatch.setattr(storage, "save_receipt", fail_once)
    monkeypatch.setattr(index, "_api", post)
    assert index.submit_manifest(uri, attempt_token=token) == operation
    with pytest.raises(VersionConflict):
        index.submit_manifest(uri, attempt_token=token)
    assert len(dropped) == len(posts) == 1


def test_dead_sender_without_evidence_cannot_resubmit_then_recovers_exact_terminal_proof(adapter, monkeypatch):
    index, storage, uri, token = adapter
    index.prepare_submission(uri, token)
    prefix = index._attempt_prefix(uri, token)
    assert index._claim_dispatch(storage, prefix, uri, token, "sending")
    ops = []

    def only_list(method, path, **kwargs):
        assert method == "GET" and path.endswith("/operations")
        return {"operations": ops}

    monkeypatch.setattr(index, "_api", only_list)
    assert index.submission_result(uri, token) == ("unknown", None)
    with pytest.raises(VersionConflict):
        index.submit_manifest(uri, attempt_token=token)
    ops.append({"name": LIB.resource + "/branches/0/operations/one", "done": True,
                "response": {"@type": "type.googleapis.com/google.cloud.discoveryengine.v1.ImportDocumentsResponse",
                             "errorConfig": {"gcsPrefix": prefix}}})
    assert index.submission_result(uri, token, read_only=True) == ("succeeded", None)
    path = index._operation_receipt(prefix) + ".terminal"
    assert path not in storage.files
    assert index.submission_result(uri, token) == ("succeeded", None)
    ops.clear()
    assert index.submission_result(uri, token) == ("succeeded", None)
    assert storage.files[path]["operation"].endswith("/operations/one")
    storage.files[path]["attempt"] = str(uuid4())
    with pytest.raises(VersionConflict):
        index.submission_result(uri, token)


@pytest.mark.parametrize(("failures", "reported"), [(0, "succeeded"), (1, "failed")])
def test_no_journal_uses_only_the_exact_scoped_terminal_response(adapter, monkeypatch, failures, reported):
    index, _, uri, token = adapter
    prefix = index._attempt_prefix(uri, token)
    op = {"name": LIB.resource + "/branches/0/operations/op1", "done": True,
          "response": {"@type": "type.googleapis.com/google.cloud.discoveryengine.v1.ImportDocumentsResponse",
                       "errorConfig": {"gcsPrefix": prefix}}, "metadata": {"failureCount": str(failures)}}
    wrong = {**op, "name": op["name"].replace(LIB.id, "foreign-store")}
    unrelated = {**op, "response": {**op["response"], "errorConfig": {"gcsPrefix": prefix + "other/"}}}
    pages = {"": {"operations": [wrong, unrelated, {"done": False}], "nextPageToken": "last"},
             "last": {"operations": [op]}}
    monkeypatch.setattr(index, "_api", lambda method, path, params: pages[params["pageToken"]])
    assert index.submission_state(uri, token) == reported
    assert index.submission_state(uri, str(uuid4())) == "unknown"
    assert index.submission_state(uri, None) == "unknown"


def test_mismatched_durable_receipt_is_never_followed(adapter):
    index, storage, uri, token = adapter
    storage.files[index._operation_receipt(index._attempt_prefix(uri, token))] = {
        "manifest": uri + ".other", "attempt": token, "operation": LIB.resource + "/branches/0/operations/op1"}
    with pytest.raises(VersionConflict, match="照合"):
        index.submission_state(uri, token)


def test_lost_http_reply_and_worker_journal_do_not_issue_a_second_post(adapter, monkeypatch):
    index, _, uri, token = adapter
    index.prepare_submission(uri, token)
    posts = []
    operations = []

    def api(method, path, **args):
        if method == "POST":
            posts.append(args["json"])
            raise Timeout("server accepted request but acknowledgement was lost")
        return {"operations": operations}

    monkeypatch.setattr(index, "_api", api)
    with pytest.raises(Timeout):
        index.submit_manifest(uri, attempt_token=token)
    assert index.submission_state(uri, token) == "unknown"
    with pytest.raises(VersionConflict):
        index.submit_manifest(uri, attempt_token=token)
    operations.append({"name": LIB.resource + "/branches/0/operations/op1", "done": True,
                       "response": {"@type": "type.googleapis.com/google.cloud.discoveryengine.v1.ImportDocumentsResponse",
                                    "errorConfig": posts[0]["errorConfig"]}})
    assert index.submission_state(uri, token) == "succeeded"
    assert len(posts) == 1


def test_explicit_rejection_survives_loss_of_main_worker_receipt(adapter, monkeypatch):
    index, _, uri, token = adapter
    index.prepare_submission(uri, token)
    response = Response()
    response.status_code = 403

    def rejected(method, path, **kwargs):
        raise HTTPError(response=response)

    monkeypatch.setattr(index, "_api", rejected)
    with pytest.raises(registration.ImportRejected):
        index.submit_manifest(uri, attempt_token=token)
    assert index.submission_state(uri, token) == "failed"


def test_long_operation_list_yields_to_other_files_and_resumes_its_page(adapter, monkeypatch):
    index, _, uri, token = adapter
    scanned = []
    op = {"name": LIB.resource + "/branches/0/operations/last", "done": True,
          "response": {"@type": "type.googleapis.com/google.cloud.discoveryengine.v1.ImportDocumentsResponse",
                       "errorConfig": {"gcsPrefix": index._attempt_prefix(uri, token)}}}

    def list_page(method, path, params):
        page = int(params["pageToken"] or 0)
        scanned.append(page)
        return {"nextPageToken": str(page + 1)} if page < 4 else {"operations": [op]}

    monkeypatch.setattr(index, "_api", list_page)
    assert index.submission_state(uri, token) == "unknown"
    assert scanned == [0, 1, 2]
    assert index.submission_state(uri, token) == "succeeded"
    assert scanned == [0, 1, 2, 3, 4]


def test_error_directory_recovers_diagnostic_without_leaking_raw_error(adapter, monkeypatch):
    index, _, uri, token = adapter
    scoped = index._attempt_prefix(uri, token)
    op = {"name": LIB.resource + "/branches/0/operations/recovered", "done":True,
          "response":{"@type":"type.googleapis.com/google.cloud.discoveryengine.v1.ImportDocumentsResponse",
                      "errorConfig":{"gcsPrefix":scoped},
                      "errorSamples":[{"code":3,"message":"Document parsing stage failure: Failed to parse the PDF file: FILE_READ_ERROR."}]},
          "metadata":{"failureCount":"1", "updateTime":"2026-12-04T18:11:18.309006Z"}}
    monkeypatch.setattr(index, "_api", lambda *a,**kw:{"operations":[op]})
    state, diagnostic = index.submission_result(uri, token)
    assert state=="failed" and diagnostic["parseFailure"] and diagnostic["parseFailureTime"]==op["metadata"]["updateTime"]
    assert "FILE_READ_ERROR" not in str(diagnostic)
    assert index.submission_result(uri, str(uuid4())) == ("unknown", None)


def test_reading_history_never_cancels_an_unsubmitted_intent(adapter, monkeypatch):
    index, storage, uri, token = adapter
    index.prepare_submission(uri, token)
    monkeypatch.setattr(index, "_api", lambda *_args, **kw: {"operations":[]})
    assert index.submission_result(uri, token, read_only=True) == ("unknown", None)
    gate = index._operation_receipt(index._attempt_prefix(uri, token)) + ".dispatch"
    assert storage.files[gate]["state"] == "ready"
