from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict


class TraceModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TraceMessage(TraceModel):
    messageId: str
    timestampJst: str
    role: Literal["user", "assistant"]
    roleLabel: str
    content: str
    mode: str
    modeStatus: Literal["recorded", "recovered", "missing", "conflicting", "invalid"] = "missing"
    modeSource: str = ""
    feedback: str
    status: str


class TracePage(TraceModel):
    nextCursor: str


class TraceMessagesResponse(TraceModel):
    status: Literal["ready", "identity_unmatched", "identity_conflict", "source_pending", "never_used"]
    messages: list[TraceMessage]
    page: TracePage
