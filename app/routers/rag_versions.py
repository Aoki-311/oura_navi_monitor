from functools import lru_cache
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Path
from pydantic import BaseModel, Field
from google.api_core.exceptions import GoogleAPIError
from google.auth.exceptions import GoogleAuthError
from requests import RequestException

from app.domain.rag_versions import LIBRARIES, Replacement, VersionConflict
from app.services.rag_commands import Commands, UnknownCommand
from app.services.rag_versions import public
from app.security.auth import AdminIdentity, require_admin

router = APIRouter(prefix="/api/admin/rag-versions", tags=["資料管理"], dependencies=[Depends(require_admin)])


@lru_cache(maxsize=1)
def service():
    return Commands()


def checked(fn, *args):
    try:
        return fn(*args)
    except UnknownCommand as exc:
        raise HTTPException(404, str(exc)) from exc
    except VersionConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except (RequestException, GoogleAPIError, GoogleAuthError) as exc:
        raise HTTPException(503, "クラウド側の結果を確認できません。現在の段階を再読込してください") from exc


def command_key(x_command_key: str = Header(pattern=r"^[A-Za-z0-9_-]{16,64}$")):
    return x_command_key


class Confirm(BaseModel):
    request: Replacement
    digest: str = Field(pattern="^[a-f0-9]{64}$")


class Action(BaseModel):
    runId: str = Field(pattern="^[a-f0-9]{32}$")
    digest: str = Field(pattern="^[a-f0-9]{64}$")
    action: Literal["next", "restore", "cancel", "park", "recall"]
    stage: str = Field(min_length=1, max_length=32)
    revision: int | None = Field(default=None, ge=0, strict=True)


@router.get("")
def libraries():
    return [{"id": lib.id, "bu": lib.bu, "folder": lib.folder, "bucket": lib.bucket} for lib in LIBRARIES.values()]


@router.post("/preview", status_code=202)
def preview(req: Replacement, admin: AdminIdentity = Depends(require_admin), key=Depends(command_key), svc=Depends(service)):
    return checked(svc.enqueue, "preview", req.model_dump(), admin.email, key)


@router.post("/register", status_code=202)
def register(body: Confirm, admin: AdminIdentity = Depends(require_admin), key=Depends(command_key), svc=Depends(service)):
    return checked(svc.enqueue, "register", body.model_dump(), admin.email, key)


@router.get("/commands/by-key/{key}")
def lookup(key: str = Path(pattern=r"^[A-Za-z0-9_-]{16,64}$"), admin: AdminIdentity = Depends(require_admin), svc=Depends(service)):
    return checked(svc.lookup, key, admin.email)


@router.get("/commands/{command_id}")
def status(command_id: str = Path(pattern=r"^[a-f0-9]{32}$"), admin: AdminIdentity = Depends(require_admin), svc=Depends(service)):
    return checked(svc.status, command_id, admin.email)


@router.post("/commands/{command_id}/resume")
def resume(command_id: str = Path(pattern=r"^[a-f0-9]{32}$"), admin: AdminIdentity = Depends(require_admin), svc=Depends(service)):
    return checked(svc.wake_again, command_id, admin.email)


@router.get("/activity")
def activity(admin: AdminIdentity = Depends(require_admin), svc=Depends(service)):
    return checked(svc.activity, admin.email)


@router.get("/{library}")
def current(library: str, svc=Depends(service)):
    if library not in LIBRARIES:
        raise HTTPException(404, "対象外のライブラリです")
    return public(checked(svc.journal.current, library))


@router.post("/{library}", status_code=202)
def advance(library: str, body: Action, admin: AdminIdentity = Depends(require_admin), key=Depends(command_key), svc=Depends(service)):
    if library not in LIBRARIES:
        raise HTTPException(404, "対象外のライブラリです")
    if body.revision is None:
        raise HTTPException(409, "画面の段階番号がありません。資料管理ページを再読込してから操作してください")
    return checked(svc.enqueue, "advance", {"library": library, **body.model_dump()}, admin.email, key)
