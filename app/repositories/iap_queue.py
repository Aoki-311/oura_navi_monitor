"""Persist each interactive roster change and reconcile only its personal IAP bindings."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from uuid import uuid4
from time import monotonic, sleep

from google.api_core.exceptions import FailedPrecondition, GoogleAPICallError, NotFound, RetryError
from google.cloud import firestore
from google.cloud.firestore_v1.base_query import FieldFilter

from app.domain.roster_records import normalize_roster_email


LEASE = timedelta(minutes=3)
OUTBOX_DELAY = timedelta(minutes=2)
OUTBOX_BATCH_SIZE = 4
OUTBOX_BUDGET_SECONDS = 45
TRANSIENT_ATTEMPTS = 3
OPEN = ("pending", "running", "failed")
DISPATCH_UNCONFIRMED = "IAP の処理依頼は保存済みです。開始を確認できません。再試行できます。"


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


def update_actions(tx, ref, actions, row):
    state = operation_state(actions)
    now = datetime.now(timezone.utc)
    changes = {"actions": actions, "state": state, "updatedAt": now}
    if row.get("warmOutbox") is True:
        changes["warmOutboxDueAt"] = now + OUTBOX_DELAY if state in {"pending", "running"} else firestore.DELETE_FIELD
    tx.update(ref, changes)


def public(row, operation_id):
    retry_reason = None
    last_update = row.get("updatedAt")
    if row["state"] == "pending" and row.get("message") == DISPATCH_UNCONFIRMED:
        retry_reason = "dispatch_unconfirmed"
    elif (row["state"] in {"pending", "running"} and isinstance(last_update, datetime)
          and last_update.tzinfo is not None and datetime.now(timezone.utc) - last_update >= 2 * LEASE):
        # History may offer recovery after two full lease periods without an
        # update. Elapsed time alone is not evidence that the operation failed.
        retry_reason = "no_recent_progress"
    ts = last_update if isinstance(last_update, datetime) else row.get("createdAt")
    return {"id": operation_id, "state": row["state"], "actions": row["actions"], "retryReason": retry_reason,
            "dispatchGeneration": row.get("dispatchGeneration", 1),
            "updatedAt": ts.isoformat() if isinstance(ts, datetime) else None,
            "message": next((a.get("message") for a in row["actions"] if a.get("message")), row.get("message"))}


class IapQueue:
    def __init__(self, db):
        self.db = db
        self.ops = db.collection("monitor_lcs_iap_operations")
        self.addresses = db.collection("monitor_lcs_iap_addresses")

    def _address(self, email):
        return self.addresses.document(sha256(email.encode()).hexdigest())

    def stage(self, tx, before, after, change, *, desired=None):
        if desired is None:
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
        for raw in list(desired):
            try:
                email = normalize_roster_email(raw)
            except ValueError:
                continue
            current = self._address(email).get(transaction=tx).to_dict() or {}
            if (raw not in {before.get("email"), after.get("email")}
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
            update_actions(tx, self.ops.document(old_id), entries, previous[old_id])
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
        row = {"state": operation_state(actions), "dispatchGeneration": 1,
               "actions": actions, "createdAt": now, "updatedAt": now,
               "actor": change["updated_by"], "change": change["change_id"]}
        if change.get("warm_iap_outbox") is True:
            row["warmOutbox"] = True
            if row["state"] in {"pending", "running"}:
                row["warmOutboxDueAt"] = now + OUTBOX_DELAY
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
        operation_id = receipt["id"]
        generation = receipt.get("dispatchGeneration", 1)
        try:
            wake(operation_id, generation)
        except Exception:
            # A timeout may follow successful delivery. Do not overwrite newer
            # progress, an explicit retry or a worker's final acknowledgement.
            ref = self.ops.document(operation_id)

            @firestore.transactional
            def mark_unconfirmed(tx):
                row = ref.get(transaction=tx).to_dict()
                if (row["state"] == "pending" and row.get("dispatchGeneration", 1) == generation
                        and row["actions"] == receipt["actions"]):
                    row["message"] = DISPATCH_UNCONFIRMED
                    tx.update(ref, {"message": DISPATCH_UNCONFIRMED})
                return public(row, operation_id)

            return mark_unconfirmed(self.db.transaction())
        return receipt

    def retry(self, operation_id, wake):
        ref = self.ops.document(operation_id)

        @firestore.transactional
        def reset(tx):
            row = ref.get(transaction=tx).to_dict()
            if row is None:
                raise KeyError("IAP の操作が見つかりません。")
            receipt = public(row, operation_id)
            if row["state"] != "failed" and not receipt["retryReason"]:
                return receipt, False
            actions = row["actions"]
            for item in actions:
                if item["state"] == "failed":
                    try:
                        normalize_roster_email(item["email"])
                    except ValueError:
                        continue
                    item.update(state="pending", message=None)
            state = operation_state(actions)
            if state not in {"pending", "running"}:
                return receipt, False
            # Cloud Tasks reserves recently completed names. Only a genuine,
            # explicit retry gets a fresh generation; concurrent clicks coalesce.
            changes = {"message": None, "state": state, "actions": actions, "updatedAt": datetime.now(timezone.utc),
                       "dispatchGeneration": receipt["dispatchGeneration"] + 1}
            if row.get("warmOutbox") is True:
                changes["warmOutboxDueAt"] = changes["updatedAt"] + OUTBOX_DELAY
            tx.update(ref, changes)
            return public({**row, **changes}, operation_id), True

        receipt, should_wake = reset(self.db.transaction())
        return self.dispatch(receipt, wake) if should_wake else receipt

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
                update_actions(tx, ref, actions, row)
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
            update_actions(tx, ref, actions, row)
            return item, address_ref, token

        return claim(self.db.transaction())

    def _finish(self, ref, index, address_ref, token, outcome, failure, *, retryable=False):
        @firestore.transactional
        def finish(tx):
            row = ref.get(transaction=tx).to_dict()
            address = address_ref.get(transaction=tx).to_dict() or {}
            if address.get("token") != token:
                return
            actions = row["actions"]
            item = actions[index]
            previous_failures = item.pop("transientFailures", 0)
            if address.get("operation") != ref.id:
                item.update(state="superseded", outcome=None, message=None)
            elif retryable and previous_failures + 1 < TRANSIENT_ATTEMPTS:
                item.update(state="pending", outcome=None, message=None, transientFailures=previous_failures + 1)
            elif failure:
                item.update(state="failed", outcome=None, message=failure)
            else:
                item.update(state="done", outcome=outcome, message=None)
            tx.update(address_ref, {"token": None, "leaseUntil": None})
            update_actions(tx, ref, actions, row)

        finish(self.db.transaction())

    def _process_actions(self, doc, policy, *, retry_transient, deadline=None):
        from app.repositories.iap_policy import IapPolicyError, IapPolicyUnavailable

        completed = 0
        waits = []
        for index in range(len(doc.to_dict()["actions"])):
            if deadline is not None and monotonic() >= deadline:
                break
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
            retryable = False
            try:
                outcome = policy.reconcile(item["email"], item["grant"], before_write=before_write)
            except LostClaim:
                failure = "処理結果を確認できませんでした。もう一度お試しください。"
                retryable = retry_transient
            except (GoogleAPICallError, RetryError):
                # The ownership check before the IAM write could not complete.
                failure = "処理状況を確認できませんでした。もう一度お試しください。"
                retryable = retry_transient
            except IapPolicyError as exc:
                failure = str(exc)
                retryable = retry_transient and isinstance(exc, IapPolicyUnavailable)
            except Exception:
                failure = "IAP の結果を確認できません。再試行してください。"
            self._finish(doc.reference, index, address, token, outcome, failure, retryable=retryable)
            completed += 1
        return completed, waits

    def process_operation(self, operation_id, policy, *, deadline=None):
        """Process only the committed receipt in this delivery. False requests redelivery."""
        ref = self.ops.document(operation_id)
        doc = ref.get()
        if not doc.exists or doc.get("state") not in {"pending", "running"}:
            return True
        self._process_actions(doc, policy, retry_transient=True, deadline=deadline)
        # Another delivery may own an unexpired lease. Let the queue back off
        # rather than holding a service instance while that lease is active.
        latest = ref.get()
        return not latest.exists or latest.get("state") not in {"pending", "running"}

    def recover_stale(self, policy, *, deadline=None):
        """Recover a bounded page of mature warm receipts, oldest scheduled date first."""
        if deadline is None:
            deadline = monotonic() + OUTBOX_BUDGET_SECONDS
        now = datetime.now(timezone.utc)
        # This sparse, single-field index is written only for open warm receipts.
        # It is also the fair queue: defer a visited item even if its claim is busy.
        query = (self.ops.where(filter=FieldFilter("warmOutboxDueAt", "<=", now))
                 .order_by("warmOutboxDueAt").limit(OUTBOX_BATCH_SIZE))
        stats = {"scanned": 0, "terminal": 0, "pending": 0, "skipped": 0, "errors": 0}
        for doc in query.get(retry=None, timeout=3):
            if monotonic() + 3 >= deadline:
                break
            stats["scanned"] += 1
            row = doc.to_dict()
            try:
                option = self.db.write_option(last_update_time=doc.update_time)
                if row.get("warmOutbox") is not True or row.get("state") not in {"pending", "running"}:
                    # A pre-upgrade Job may have finished a warm receipt without
                    # removing the newer scheduling field.
                    doc.reference.update({"warmOutboxDueAt": firestore.DELETE_FIELD}, option, retry=None, timeout=3)
                    stats["skipped"] += 1
                    continue
                changed = row.get("updatedAt")
                valid_time = isinstance(changed, datetime) and changed.tzinfo is not None
                next_due = max(now, changed) + OUTBOX_DELAY if valid_time else now + OUTBOX_DELAY
                doc.reference.update({"warmOutboxDueAt": next_due}, option, retry=None, timeout=3)
                if not valid_time:
                    raise ValueError("Malformed IAP receipt time")
                if changed + OUTBOX_DELAY > now:
                    stats["skipped"] += 1
                    continue
                terminal = self.process_operation(doc.id, policy, deadline=deadline)
                stats["terminal" if terminal else "pending"] += 1
            except (FailedPrecondition, NotFound):
                # A concurrent delivery progressed this receipt after the query.
                stats["skipped"] += 1
            except (GoogleAPICallError, RetryError, KeyError, ValueError, TypeError, IndexError):
                stats["errors"] += 1
        return stats

    def drain(self, policy):
        completed = 0
        while True:
            worked = False
            waits = []
            rows = self.ops.where(filter=FieldFilter("state", "in", ["pending", "running"])).stream()
            for doc in rows:
                count, locked = self._process_actions(doc, policy, retry_transient=False)
                completed += count
                worked = worked or count > 0
                waits.extend(locked)
            if not worked:
                if waits:
                    # A freshly dispatched Job may be the only survivor after
                    # the previous worker died between claiming and IAM readback.
                    remaining = (min(waits) - datetime.now(timezone.utc)).total_seconds()
                    sleep(max(0, min(remaining, 5)))
                    continue
                return completed
