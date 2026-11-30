from __future__ import annotations

import unicodedata
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query

from app.domain.user_identity import analytics_person_number, attach_person_numbers, matches_person_number
from app.contracts.analytics import ConversationsResponse
from app.contracts.trace import TraceMessagesResponse
from app.dependencies import get_conversation_history_repository, get_user_directory_repository
from app.domain.analysis_scopes import AnalysisScope
from app.domain.roster_records import read_canonical_roster_collection
from app.repositories.conversation_history import ConversationHistoryRepository, MessageHistoryChanged
from app.repositories.user_directory import UserDirectoryRepository
from app.security.management_refs import ManagementRefs, management_key
from app.security.auth import AdminIdentity, require_admin

router = APIRouter(prefix="/api/trace", tags=["conversation"])


HistoryView = Literal["analysis", "inactive_management"]


def _trace_target(
    view: HistoryView = "analysis",
    roster_id: str = Query(default="", max_length=80),
    management_ref: str = Query(default="", max_length=2048),
    admin: AdminIdentity = Depends(require_admin),
    directory: UserDirectoryRepository = Depends(get_user_directory_repository),
) -> str:
    if view == "analysis" and roster_id and not management_ref:
        return roster_id
    if view == "inactive_management" and management_ref and not roster_id:
        return ManagementRefs(management_key(directory), admin.email).resolve(management_ref)
    raise HTTPException(status_code=404, detail="user not found")


def _trace_user(directory: UserDirectoryRepository, roster_id: str, view: HistoryView) -> dict:
    records = read_canonical_roster_collection(
        directory.list_users(include_inactive=True)
    )
    if view == "analysis":
        records = [record for record in records if record.identity_eligible and record.evaluation.membership.includes(AnalysisScope.USER_MAP)]
        attach_person_numbers([record.value for record in records], directory)
    matches = [
        record
        for record in records
        if (matches_person_number(record.value, roster_id) if view == "analysis" else record.value.get("roster_id") == roster_id)
    ]
    if len(matches) != 1 or not matches[0].identity_eligible:
        raise HTTPException(status_code=404, detail="user not found")
    record = matches[0]
    if view == "inactive_management":
        if record.value.get("is_active") is not False:
            raise HTTPException(status_code=404, detail="user not found")
    elif not record.evaluation.membership.includes(AnalysisScope.USER_MAP):
        raise HTTPException(status_code=404, detail="user not found")
    return record.value


def _title_identity_text(value: object) -> str:
    return "".join(unicodedata.normalize("NFKC", str(value or "")).casefold().split())


@router.get("/conversations", response_model=ConversationsResponse)
def trace_conversations(
    roster_id: str = Depends(_trace_target),
    space: Literal["lcs", "misw"] = "lcs",
    view: HistoryView = "analysis",
    cursor: str = Query(default="", max_length=1500),
    limit: int = Query(default=200, ge=1, le=500),
    _admin: AdminIdentity = Depends(require_admin),
    directory: UserDirectoryRepository = Depends(get_user_directory_repository),
    conversations: ConversationHistoryRepository = Depends(get_conversation_history_repository),
) -> dict:
    user = _trace_user(directory, roster_id, view)
    conversations = conversations.for_space(space)
    status, chat_user_id = _source_owner(conversations, user)
    if status != "ready":
        return {"conversations": [], "page": {"nextCursor": ""}, "status": status}
    try:
        result = conversations.conversation_page(chat_user_id=chat_user_id, limit=limit, cursor=cursor)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if view != "analysis":
        return result
    identifiers = {_title_identity_text(user.get(field)) for field in ("name", "email")} - {""}
    if analytics_person_number(user) != user.get("roster_id"):
        identifiers.add(_title_identity_text(user.get("roster_id")))
    rows = []
    for row in result["conversations"]:
        title = _title_identity_text(row["title"])
        if any(value in title for value in identifiers):
            row = {**row, "title": ""}
        rows.append(row)
    return {**result, "conversations": rows}


def _source_owner(conversations: ConversationHistoryRepository | None, user: dict) -> tuple[str, str]:
    if conversations is None:
        return "source_pending", ""
    return conversations.resolve_owner(user)


@router.get("/messages", response_model=TraceMessagesResponse)
def trace_messages(
    roster_id: str = Depends(_trace_target),
    conversation_id: str = Query(min_length=1, max_length=180, pattern=r"^[^/]+$"),
    space: Literal["lcs", "misw"] = "lcs",
    view: HistoryView = "analysis",
    limit: int = Query(default=100, ge=1, le=500),
    cursor: str = Query(default="", max_length=1500),
    _admin: AdminIdentity = Depends(require_admin),
    directory: UserDirectoryRepository = Depends(get_user_directory_repository),
    conversations: ConversationHistoryRepository = Depends(get_conversation_history_repository),
) -> dict:
    user = _trace_user(directory, roster_id, view)
    conversations = conversations.for_space(space)
    status, chat_user_id = _source_owner(conversations, user)
    if status != "ready":
        return {"messages": [], "page": {"nextCursor": ""}, "status": status}
    try:
        result = conversations.list_messages(
            chat_user_id=chat_user_id,
            conversation_id=conversation_id,
            limit=limit,
            cursor=cursor,
        )
    except MessageHistoryChanged as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {**result, "status": "ready"}
