from collections import Counter

from app.domain.identity_reconciliation import VerifiedRoot, reconcile_identities


def user(email, subject="", root="", **extra):
    return {"email": email, "user_id": subject, "chat_user_id": root, **extra}


def source(email, subject, key, space="lcs"):
    return VerifiedRoot(space, key, subject, email)


def test_stable_subject_moves_without_reassigning_recycled_address():
    users = {"original": user("old@example.com", "001", "root"), "healthy": user("healthy@example.com")}
    roots = [source("old@example.com", "other", "new-person"), source("new@example.com", "001", "root"),
             source("healthy@example.com", "002", "healthy-root")]
    plans = reconcile_identities(users, roots)
    assert plans["original"].subject == "001" and plans["original"].email == "new@example.com"
    assert plans["healthy"].subject == "002"


def test_historical_address_and_duplicate_roots_are_independently_quarantined():
    users = {"original": user("new@example.com", "001", "first",
                              identity_email_history=[{"email":"old@example.com"}]),
             "next": user("old@example.com"), "ambiguous": user("two@example.com")}
    roots = [source("new@example.com","001","first"), source("old@example.com","002","other"),
             source("two@example.com","003","a"), source("two@example.com","003","b")]
    plans = reconcile_identities(users, roots)
    assert not plans["original"].review
    assert plans["next"].review["code"] == "previous_employee_email"
    assert plans["ambiguous"].review["code"] == "duplicate_verified_root"


def test_duplicate_claims_abstain_but_verified_spaces_can_share_a_person():
    users = {"a": user("old@example.com","001","a"), "b": user("new@example.com"),
             "c": user("both@example.com","003","lcs-root")}
    root = source("new@example.com", "001", "a")
    plans = reconcile_identities(users, [root, source("both@example.com","003","lcs-root"),
                                         source("both@example.com","003","misw-root","misw")])
    assert plans["a"].review == {"code":"new_email_already_registered","verified_email":"new@example.com","related_roster_ids":["b"]}
    assert plans["b"].review["related_roster_ids"] == ["a"]
    assert plans["c"].root == "lcs-root" and not plans["c"].review
    users["b"]["user_id"] = "001"
    assert all(plan.review["code"] == "roster_identity_conflict"
               for plan in reconcile_identities(users, [root]).values())

def test_malformed_person_never_prevents_an_unrelated_verified_rename():
    for bad_history in ([{}], ["broken"], "broken"):
        users = {"healthy": user("old@example.com", "001", "first"),
                 "broken": user("broken@example.com", identity_email_history=bad_history)}
        plans = reconcile_identities(users, [source("new@example.com", "001", "first")])
        assert plans["healthy"].email == "new@example.com" and not plans["healthy"].review
        assert plans["broken"].review["code"] == "invalid_identity_metadata"

def test_unrostered_verified_subject_is_counted_once_across_spaces():
    issues = Counter()
    assert reconcile_identities({}, [source("x@example.com", "first", "lcs"),
        source("x@example.com", "first", "r2", "misw")], issues=issues) == {}
    assert issues == {"verified_chat_root_without_roster": 1}

def test_live_read_rejects_multiple_verified_roots_even_when_preferred_exists():
    from types import SimpleNamespace
    from app.domain.production_chat import resolve_root
    payload = {"subject": "001", "identityVerified": True, "userEmail": "a@example.com"}
    row = SimpleNamespace(id="original", exists=True, to_dict=lambda: payload)
    root = SimpleNamespace(get=lambda **kwargs: row)
    query = SimpleNamespace()
    query.where = lambda **kwargs: query
    query.limit = lambda n: query
    query.stream = lambda **kwargs: [row, SimpleNamespace(id="duplicate")]
    query.document = lambda key: root
    assert resolve_root(query, user("a@example.com", "001", "original")) == ("identity_conflict", None)

def test_malformed_verified_root_blocks_only_its_candidate():
    from app.domain.production_chat import read_verified_root
    users = {"broken": user("broken@example.com"), "healthy": user("healthy@example.com")}
    roots = [read_verified_root("lcs","bad",{"identityVerified":True,"subject":{"bad":"value"},
                                          "userEmail":"broken@example.com"}), source("healthy@example.com","ok","root")]
    plans = reconcile_identities(users, roots)
    assert plans["broken"].review["code"] == "invalid_verified_root"
    assert plans["healthy"].subject == "ok" and not plans["healthy"].review
