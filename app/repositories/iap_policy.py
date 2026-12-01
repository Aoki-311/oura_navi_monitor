"""Manage individual web-user bindings on the production LCS service policy."""
from copy import deepcopy
from time import monotonic, sleep

from google.auth.exceptions import GoogleAuthError, TransportError
from requests import RequestException

from app.domain.roster_records import normalize_roster_email


ACCESSOR = "roles/iap.httpsResourceAccessor"
RESOURCE = "projects/643644246736/iap_web/cloud_run-us-central1/services/lcs-rag-app"
POLICY_URL = "https://iap.googleapis.com/v1/" + RESOURCE
UNCONFIRMED = "IAP の個別権限を確認できませんでした。再試行してください。"
BINDING_REVIEW = "IAP の既存の条件を保持したまま操作できません。管理者に設定を確認してください。"


class IapPolicyError(RuntimeError):
    """Operator-safe diagnostic. Provider errors can contain member addresses."""


class IapPolicyUnavailable(IapPolicyError):
    """The provider may recover, or a completed write still needs readback."""


def _edit(policy, accessors, member, grant):
    """Return whether a write is needed and the membership expected on readback."""
    direct = [b for b in accessors if any(m.casefold() == member for m in b["members"])]
    if grant and direct:
        if any("condition" not in b for b in direct):
            return False, "already_granted"
        if any(b["condition"] == {} for b in direct):
            return False, "already_listed"
        return False, "already_conditional"
    if not grant and not direct:
        return False, "already_absent"

    # The production API returns an empty condition object for its membership
    # list. Preserve this representation without inferring what access it gives.
    opaque = [b for b in accessors if b.get("condition") == {}]
    if opaque and len(accessors) != 1:
        raise IapPolicyError(BINDING_REVIEW)
    if grant:
        if opaque:
            opaque[0]["members"].append(member)
            return True, "already_listed"
        if not accessors:
            policy.setdefault("bindings", []).append({"role": ACCESSOR, "members": [member]})
            return True, "already_granted"
        open_bindings = [b for b in accessors if "condition" not in b]
        if len(open_bindings) != 1:
            raise IapPolicyError(BINDING_REVIEW)
        open_bindings[0]["members"].append(member)
        return True, "already_granted"

    remaining = [b for b in accessors if any(m.casefold() != member for m in b["members"])]
    if opaque and not remaining:
        # Removing the last member would destroy the only opaque template.
        raise IapPolicyError(BINDING_REVIEW)
    for binding in direct:
        binding["members"] = [value for value in binding["members"] if value.casefold() != member]
        if not binding["members"]:
            policy["bindings"].remove(binding)
    return True, "already_absent"


def _readable(policy):
    if not isinstance(policy, dict) or not isinstance(policy.get("etag"), str) or not policy["etag"]:
        return False
    bindings = policy.get("bindings", [])
    version = policy.get("version", 1)
    if not isinstance(bindings, list) or type(version) is not int or version not in (0, 1, 3):
        return False
    return all(
        isinstance(b, dict) and isinstance(b.get("role"), str) and "_withcond_" not in b["role"]
        and isinstance(b.get("members"), list) and all(isinstance(m, str) for m in b["members"])
        and ("condition" not in b or version == 3 and isinstance(b["condition"], dict)
             and (b["condition"] == {} or isinstance(b["condition"].get("expression"), str)
                  and bool(b["condition"]["expression"].strip())))
        for b in bindings
    )


class LcsIapPolicy:
    def __init__(self, http, *, deadline=None):
        self.http = http
        self.deadline = deadline

    def _post(self, method, body):
        timeout = (3, 8)
        if self.deadline is not None:
            remaining = self.deadline - monotonic()
            if remaining < 1:
                raise IapPolicyUnavailable(UNCONFIRMED)
            timeout = (min(3, remaining / 2), min(8, remaining / 2))
        try:
            response = self.http.post(f"{POLICY_URL}:{method}", json=body, timeout=timeout, allow_redirects=False)
        except (RequestException, TransportError) as exc:
            raise IapPolicyUnavailable(UNCONFIRMED) from exc
        except GoogleAuthError as exc:
            if exc.retryable:
                raise IapPolicyUnavailable(UNCONFIRMED) from exc
            raise IapPolicyError("IAP の設定権限を確認してから再試行してください。") from exc
        if response.status_code in (401, 403):
            raise IapPolicyError("IAP の設定権限を確認してから再試行してください。")
        if response.status_code == 404:
            raise IapPolicyError("本番の lcs-rag-app の IAP 設定を確認してください。")
        return response

    def _read(self):
        response = self._post("getIamPolicy", {"options": {"requestedPolicyVersion": 3}})
        if response.status_code in (408, 409, 412, 429) or response.status_code >= 500:
            raise IapPolicyUnavailable(UNCONFIRMED)
        if response.status_code != 200:
            raise IapPolicyError(UNCONFIRMED)
        try:
            policy = response.json()
        except ValueError as exc:
            raise IapPolicyError(UNCONFIRMED) from exc
        if not _readable(policy):
            raise IapPolicyError("IAP ポリシーの版または内容を確認できません。再試行してください。")
        return policy

    def reconcile(self, email, enabled, *, before_write=None):
        """Bounded read/modify/write with etag, followed by an independent readback."""
        member = "user:" + normalize_roster_email(email)
        if type(enabled) is not bool:
            raise ValueError("A boolean grant state is required")
        attempted_change = False
        expected_membership = None
        preserve_opaque_template = False
        for attempt in range(5):
            policy = deepcopy(self._read())
            accessors = [b for b in policy.get("bindings", []) if b["role"] == ACCESSOR]
            sole_opaque = len(accessors) == 1 and accessors[0].get("condition") == {}
            if preserve_opaque_template and not sole_opaque:
                raise IapPolicyError(BINDING_REVIEW)
            change, outcome = _edit(policy, accessors, member, enabled)
            if expected_membership is not None and outcome != expected_membership:
                raise IapPolicyError(BINDING_REVIEW)
            if not change:
                if attempted_change:
                    return "granted" if enabled else "revoked"
                return outcome
            if attempt == 4:
                break
            if before_write is not None:
                before_write()
            expected_membership = outcome
            preserve_opaque_template = sole_opaque
            policy["version"] = 3
            try:
                response = self._post("setIamPolicy", {"policy": policy})
            except IapPolicyUnavailable:
                # A transport timeout can follow a committed change. Re-read
                # before issuing a second write or reporting its final status.
                attempted_change = True
            else:
                status = response.status_code
                if status in (200, 408) or status >= 500:
                    attempted_change = True
                elif status not in (409, 412, 429):
                    raise IapPolicyError(UNCONFIRMED)
            sleep(0.15 * (2 ** attempt))
        raise IapPolicyUnavailable(UNCONFIRMED)
