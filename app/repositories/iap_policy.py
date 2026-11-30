"""Manage individual web-user bindings on the production LCS service policy."""
from copy import deepcopy
from time import sleep

from requests import RequestException

from app.domain.roster_records import normalize_roster_email


ACCESSOR = "roles/iap.httpsResourceAccessor"
RESOURCE = "projects/643644246736/iap_web/cloud_run-us-central1/services/lcs-rag-app"
POLICY_URL = "https://iap.googleapis.com/v1/" + RESOURCE
UNCONFIRMED = "IAP の個別権限を確認できませんでした。再試行してください。"


class IapPolicyError(RuntimeError):
    """Operator-safe diagnostic. Provider errors can contain member addresses."""


def _edit(policy, member, grant):
    """Edit the fresh policy in place. Return (whether to write, operator outcome)."""
    direct = []
    open_binding = None
    for binding in policy.get("bindings", []):
        if binding["role"] != ACCESSOR:
            continue
        if "condition" not in binding:
            open_binding = binding
        if any(value.casefold() == member for value in binding["members"]):
            direct.append(binding)

    if grant:
        if direct:
            unconditional = any("condition" not in binding for binding in direct)
            return False, "already_granted" if unconditional else "already_conditional"
        if open_binding is None:
            open_binding = {"role": ACCESSOR, "members": []}
            policy.setdefault("bindings", []).append(open_binding)
        open_binding["members"].append(member)
        return True, "granted"

    if not direct:
        return False, "already_absent"
    for binding in direct:
        binding["members"] = [value for value in binding["members"] if value.casefold() != member]
        if not binding["members"]:
            policy["bindings"].remove(binding)
    return True, "revoked"


def _readable(policy):
    if not isinstance(policy, dict) or not isinstance(policy.get("etag"), str) or not policy["etag"]:
        return False
    bindings = policy.get("bindings", [])
    if not isinstance(bindings, list) or policy.get("version", 1) not in (0, 1, 3):
        return False
    return all(
        isinstance(b, dict) and isinstance(b.get("role"), str) and "_withcond_" not in b["role"]
        and isinstance(b.get("members"), list) and all(isinstance(m, str) for m in b["members"])
        and ("condition" not in b or policy.get("version") == 3
             and isinstance(b["condition"], dict) and bool(b["condition"].get("expression")))
        for b in bindings
    )


class LcsIapPolicy:
    def __init__(self, http):
        self.http = http

    def _post(self, method, body):
        try:
            response = self.http.post(f"{POLICY_URL}:{method}", json=body, timeout=(3, 8), allow_redirects=False)
        except RequestException as exc:
            raise IapPolicyError(UNCONFIRMED) from exc
        if response.status_code in (401, 403):
            raise IapPolicyError("IAP の設定権限を確認してから再試行してください。")
        if response.status_code == 404:
            raise IapPolicyError("本番の lcs-rag-app の IAP 設定を確認してください。")
        return response

    def _read(self):
        response = self._post("getIamPolicy", {"options": {"requestedPolicyVersion": 3}})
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
        for attempt in range(5):
            policy = deepcopy(self._read())
            change, outcome = _edit(policy, member, enabled)
            if not change:
                if attempted_change and outcome in ("already_granted", "already_absent"):
                    return "granted" if enabled else "revoked"
                return outcome
            if attempt == 4:
                break
            if before_write is not None:
                before_write()
            policy["version"] = 3
            try:
                response = self._post("setIamPolicy", {"policy": policy})
            except IapPolicyError as exc:
                # A transport timeout can follow a committed change. Re-read
                # before issuing a second write or reporting its final status.
                if not isinstance(exc.__cause__, RequestException):
                    raise
                attempted_change = True
            else:
                status = response.status_code
                if status == 200 or status >= 500:
                    attempted_change = True
                elif status not in (409, 412, 429):
                    raise IapPolicyError(UNCONFIRMED)
            sleep(0.15 * (2 ** attempt))
        raise IapPolicyError(UNCONFIRMED)
