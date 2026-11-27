"""Business-space attribution for the production chat source."""

from google.api_core.exceptions import GoogleAPICallError

from google.cloud.firestore_v1.base_query import FieldFilter

from app.domain.identity_reconciliation import VerifiedRoot
from app.domain.roster_records import normalize_roster_email


def read_verified_root(space, key, data):
    if data.get("identityVerified") is not True:
        return None
    try:
        email = normalize_roster_email(data.get("userEmail")) if isinstance(data.get("userEmail"), str) else ""
    except ValueError:
        email = ""
    raw_subject = data.get("subject")
    return VerifiedRoot(space, key, raw_subject.strip() if isinstance(raw_subject, str) else "", email)


def conversation_space(conversation: dict) -> str:
    # A Firestore document has no Cloud Run revision. Dates alone cannot
    # transfer a reviewed writer's exclusive window onto this conversation.
    tags = {str(conversation[key]).strip() for key in ("space_id", "spaceId") if key in conversation}
    return tags.pop() if len(tags) == 1 and tags <= {"lcs", "misw"} else "unattributed"


def accepts_lcs_conversation(conversation: dict) -> bool:
    tags = [str(conversation[key]).strip() for key in ("space_id", "spaceId") if key in conversation]
    return all(tag == "lcs" for tag in tags)


def matches_chat_source(payload: dict, source_space: str) -> bool:
    if source_space == "lcs":
        return accepts_lcs_conversation(payload)
    return source_space == "misw" and conversation_space(payload) == "misw"


def production_roots(settings) -> dict[str, str]:
    roots = {"lcs": settings.monitor_firestore_chat_collection}
    if getattr(settings, "misw_logs_enabled", False):
        roots["misw"] = settings.monitor_misw_chat_collection
    return roots


def source_profile(roots: dict[str, str]) -> str:
    return "|".join(f"{space}:{root}" for space, root in sorted(roots.items()))


def confirmed_source_settings(settings, client):
    """A configured MisW collection is usable only after reading its production sample."""
    if not getattr(settings, "misw_logs_enabled", False):
        return settings
    # Reference is relative to the configured root. No other project, database,
    # collection or space can be authorized by this value.
    parts = settings.monitor_misw_source_evidence.split("/")
    if len(parts) == 3 and parts[1] == "conversations" and all(
            part not in ("", ".", "..") for part in parts):
        try:
            owner = client.collection(settings.monitor_misw_chat_collection).document(parts[0])
            source = owner.get()
            root = read_verified_root("misw", parts[0], source.to_dict() or {}) if source.exists else None
            if root and root.subject and "@" not in root.subject and root.email:
                chat = owner.collection("conversations").document(parts[2]).get()
                if chat.exists and conversation_space(chat.to_dict() or {}) == "misw":
                    return settings
        except GoogleAPICallError:
            # An unavailable optional source must not interrupt LCS.
            pass
    return settings.model_copy(update={"monitor_misw_chat_collection": "", "monitor_misw_source_evidence": ""})


def scoped_id(raw: str, space: str) -> str:
    if not raw:
        return ""
    if space == "misw":
        return "misw:" + raw
    if raw.startswith(("misw:", "lcs:")):
        return "lcs:" + raw
    return raw


def resolve_root(collection, user: dict, *, alternate: bool = False, read_args=None):
    """Resolve a production root without transferring an existing employee's identity."""
    if user.get("identity_review"):
        return "identity_conflict", None
    options = read_args or {}
    subject = str(user.get("user_id") or "").strip()
    email = str(user.get("email") or "").strip().casefold()
    preferred = str(user.get("chat_user_id") or "").strip()
    if not (subject and email and preferred):
        return "identity_unmatched", None
    reference = collection.document(preferred)
    row = reference.get(**options)
    has_preferred = row.exists
    if not has_preferred:
        if not alternate:
            return "identity_unmatched", None
        matches = _verified_subject_roots(collection, subject, options)
        if not matches:
            # A missing user in an empty or unreadable collection is not proof
            # of zero activity, including when another BU is healthy.
            samples = collection.where(filter=FieldFilter("identityVerified", "==", True)).limit(2).stream(**options)
            for sample in samples:
                root = read_verified_root("", "", sample.to_dict() or {})
                if root and root.subject and "@" not in root.subject and root.email:
                    return "never_used", None
            return "source_pending", None
        if len(matches) != 1:
            return "identity_conflict", None
        row = matches[0]
        reference = row.reference
    data = row.to_dict() or {}
    if (data.get("identityVerified") is not True or data.get("subject") != subject
            or str(data.get("userEmail") or "").strip().casefold() != email):
        return "identity_conflict", None
    if has_preferred:
        # A second verified root can appear between scheduled refreshes.
        matches = _verified_subject_roots(collection, subject, options)
        if len(matches) != 1 or matches[0].id != preferred:
            return "identity_conflict", None
    return "ready", reference


def _verified_subject_roots(collection, subject, options):
    return list(collection.where(filter=FieldFilter("subject", "==", subject))
                .where(filter=FieldFilter("identityVerified", "==", True)).limit(2).stream(**options))


def accepts_child(payload: dict, space: str) -> bool:
    if "spaceId" not in payload and "space_id" not in payload:
        return True
    return matches_chat_source(payload, space)
