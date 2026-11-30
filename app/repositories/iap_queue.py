"""Persist each interactive roster change and reconcile only its personal IAP bindings."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from uuid import uuid4
from time import sleep

from google.cloud import firestore
from google.cloud.firestore_v1.base_query import FieldFilter

from app.domain.roster_records import normalize_roster_email


LEASE = timedelta(minutes=3)
OPEN = ("pending", "running", "failed")


class LostClaim(Exception):
    """Another request now owns this email; discard this worker's acknowledgement."""


def transitions(before, after, action):
    """Return the previous address to withdraw before opening any new address."""
    old = str(before.get("email") or "").strip().casefold()
    new = str(after.get("email") or "").strip().casefold()
    managed = before.get("iap_managed_email", "")
    active = after.get("is_active") is True and not after.get("is_deleted")
    if action == "create" and not active:
        return {}
    if (action == "update" and old == new
            and before.get("is_active") == after.get("is_active")):
        return {}
    desired = {}
    for address in (managed, old):
        if address and (address != new or not active):
            desired[address] = False
    desired[new] = active
    return desired


def operation_state(actions):
    states = {item["state"] for item in actions}
    if "running" in states:
        return "running"
    if any(a["state"] == "pending" and not a["grant"] for a in actions):
        return "pending"
    return next((s for s in ("failed", "pending", "superseded") if s in states), "done")


def update_actions(tx, ref, actions):
    tx.update(ref, {"actions": actions, "state": operation_state(actions), "updatedAt": datetime.now(timezone.utc)})


def public(row, operation_id):
    return {"id": operation_id, "state": row["state"], "actions": row["actions"],
            "message": next((a.get("message") for a in row["actions"] if a.get("message")), row.get("message"))}


class IapQueue:
    def __init__(self, db):
        self.db = db
        self.ops = db.collection("monitor_lcs_iap_operations")
        self.addresses = db.collection("monitor_lcs_iap_addresses")

    def _address(self, email):
        return self.addresses.document(sha256(email.encode()).hexdigest())

    def stage(self, tx, before, after, change):
        desired = transitions(before, after, change["action"])
        if not desired:
            return None
        # A second rename must carry any outstanding withdrawal from the first.
        # Only carry an address while this roster operation still owns its intent.
        prior_id = before.get("iap_operation")
        previous = {}
        if prior_id:
            prior = self.ops.document(prior_id).get(transaction=tx).to_dict()
            if prior:
                previous[prior_id] = prior
                carry = {}
                for item in prior["actions"]:
                    addr = item["email"]
                    if not item["grant"] and item["state"] not in {"done", "superseded"}:
                        current = self._address(addr).get(transaction=tx).to_dict() or {}
                        if current.get("operation") == prior_id:
                            carry[addr] = False
                desired = {**carry, **desired}
        # Retire only matching actions. Another address in the previous operation
        # may still need work, for example the old email in a rename.
        displaced = {}
        owner = change.get("target_id") or after.get("roster_id")
        historical = before.get("iap_managed_email")
        for raw in list(desired):
            try:
                email = normalize_roster_email(raw)
            except ValueError:
                continue
            current = self._address(email).get(transaction=tx).to_dict() or {}
            if (raw == historical and raw not in {before.get("email"), after.get("email")}
                    and current.get("owner") and current["owner"] != owner):
                # An unbound address can be reassigned after an unrelated
                # import. A historical pointer cannot withdraw its new owner's access.
                del desired[raw]
                continue
            old_id = current.get("operation")
            if old_id:
                if old_id not in previous:
                    previous[old_id] = self.ops.document(old_id).get(transaction=tx).to_dict()
                displaced.setdefault(old_id, set()).add(email)
        for old_id, addresses in displaced.items():
            if not previous[old_id]:
                continue
            entries = previous[old_id]["actions"]
            for item in entries:
                if item["email"] in addresses and item["state"] not in {"done", "superseded"}:
                    item.update(state="superseded", outcome=None, message=None)
            update_actions(tx, self.ops.document(old_id), entries)
        op = self.ops.document(uuid4().hex)
        actions = []
        for raw, grant in sorted(desired.items(), key=lambda pair: pair[1]):
            try:
                email = normalize_roster_email(raw)
            except ValueError:
                # A malformed legacy address must not grant permission or prevent
                # archival. Keep the failure visible for the administrator.
                actions.append({"email": raw, "grant": grant, "state": "failed", "outcome": None,
                                "message": "メールアドレスを特定できません。IAP の個別権限を確認してください。"})
                continue
            tx.set(self._address(email), {"operation": op.id, "owner": owner}, merge=True)
            actions.append({"email": email, "grant": grant, "state": "pending", "outcome": None})
        now = change["updated_at"]
        row = {"state": operation_state(actions),
               "actions": actions, "createdAt": now, "updatedAt": now,
               "actor": change["updated_by"], "change": change["change_id"]}
        tx.create(op, row)
        return public(row, op.id)

    def status(self, operation_id):
        row = self.ops.document(operation_id).get().to_dict()
        if not row:
            raise KeyError("IAP の操作が見つかりません。")
        return public(row, operation_id)

    def latest(self, ids):
        refs = [self.ops.document(key) for key in set(ids)]
        return {doc.id: public(doc.to_dict(), doc.id) for doc in self.db.get_all(refs) if doc.exists}

    def operations(self, *, open_only):
        if open_only:
            query = self.ops.where(filter=FieldFilter("state", "in", list(OPEN)))
        else:
            query = self.ops.order_by("createdAt", direction=firestore.Query.DESCENDING).limit(20)
        rows = query.stream()
        return [public(doc.to_dict(), doc.id) for doc in rows]

    def dispatch(self, receipt, wake):
        if receipt["state"] not in {"pending", "running"}:
            return receipt
        try:
            wake()
        except Exception:
            # Dispatch may have reached Cloud Run. The original operation is
            # durable; a retry can wake it again without touching the roster.
            message = "IAP の処理依頼は保存済みです。開始を確認できません。再試行できます。"
            self.ops.document(receipt["id"]).update({"message": message})
            return {**receipt, "message": message}
        return receipt

    def retry(self, operation_id, wake):
        ref = self.ops.document(operation_id)

        @firestore.transactional
        def reset(tx):
            row = ref.get(transaction=tx).to_dict()
            if row is None:
                raise KeyError("IAP の操作が見つかりません。")
            actions = row["actions"]
            for item in actions:
                if item["state"] == "failed":
                    try:
                        normalize_roster_email(item["email"])
                    except ValueError:
                        continue
                    item.update(state="pending", message=None)
            tx.update(ref, {"message": None})
            update_actions(tx, ref, actions)

        reset(self.db.transaction())
        return self.dispatch(self.status(operation_id), wake)

    def _claim(self, ref, index):
        @firestore.transactional
        def claim(tx):
            row = ref.get(transaction=tx).to_dict()
            actions = row["actions"]
            item = actions[index]
            if item["state"] not in {"pending", "running"}:
                return None
            address_ref = self._address(item["email"])
            address = address_ref.get(transaction=tx).to_dict() or {}
            if address.get("operation") != ref.id:
                item.update(state="superseded", outcome=None, message=None)
                update_actions(tx, ref, actions)
                return None
            # On a rename, release the old address before opening the new one.
            if item["grant"] and any(not a["grant"] and a["state"] not in {"done", "superseded"} for a in actions):
                return None
            now = datetime.now(timezone.utc)
            if address.get("leaseUntil") and address["leaseUntil"] > now:
                return address["leaseUntil"]
            token = uuid4().hex
            tx.update(address_ref, {"token": token, "leaseUntil": now + LEASE})
            item.update(state="running", message=None)
            tx.update(ref, {"message": None})
            update_actions(tx, ref, actions)
            return item, address_ref, token

        return claim(self.db.transaction())

    def _finish(self, ref, index, address_ref, token, outcome, failure):
        @firestore.transactional
        def finish(tx):
            row = ref.get(transaction=tx).to_dict()
            address = address_ref.get(transaction=tx).to_dict() or {}
            if address.get("token") != token:
                return
            actions = row["actions"]
            item = actions[index]
            if address.get("operation") != ref.id:
                item.update(state="superseded", outcome=None, message=None)
            elif failure:
                item.update(state="failed", outcome=None, message=failure)
            else:
                item.update(state="done", outcome=outcome, message=None)
            tx.update(address_ref, {"token": None, "leaseUntil": None})
            update_actions(tx, ref, actions)

        finish(self.db.transaction())

    def drain(self, policy):
        from app.repositories.iap_policy import IapPolicyError

        completed = 0
        while True:
            worked = False
            waits = []
            rows = self.ops.where(filter=FieldFilter("state", "in", ["pending", "running"])).stream()
            for doc in rows:
                for index in range(len(doc.to_dict()["actions"])):
                    claim = self._claim(doc.reference, index)
                    if isinstance(claim, datetime):
                        waits.append(claim)
                        continue
                    if not claim:
                        continue
                    item, address, token = claim
                    def before_write():
                        latest = address.get().to_dict() or {}
                        if (latest.get("operation") != doc.id or latest.get("token") != token
                                or latest["leaseUntil"] <= datetime.now(timezone.utc)):
                            raise LostClaim()
                    outcome = failure = None
                    try:
                        outcome = policy.reconcile(item["email"], item["grant"], before_write=before_write)
                    except LostClaim:
                        failure = "新しい操作が優先されました。"
                    except IapPolicyError as exc:
                        failure = str(exc)
                    except Exception:
                        failure = "IAP の結果を確認できません。再試行してください。"
                    self._finish(doc.reference, index, address, token, outcome, failure)
                    completed += 1
                    worked = True
            if not worked:
                if waits:
                    # A freshly dispatched Job may be the only survivor after
                    # the previous worker died between claiming and IAM readback.
                    remaining = (min(waits) - datetime.now(timezone.utc)).total_seconds()
                    sleep(max(0, min(remaining, 5)))
                    continue
                return completed
