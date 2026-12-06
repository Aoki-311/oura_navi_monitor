from functools import lru_cache
from io import BytesIO
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query, Request
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
from google.api_core.exceptions import GoogleAPIError
from google.auth.exceptions import GoogleAuthError
from requests import RequestException

from app.domain.rag_versions import LIBRARIES, Replacement, VersionConflict
from app.services.material_release_window import material_write_window
from app.services.rag_commands import Commands, UnknownCommand
from app.services.rag_uploads import DOCUMENT_ID, MAX_UPLOAD_BYTES, MaterialUploads, uploaded_filename
from app.services.rag_versions import public
from app.security.auth import AdminIdentity, require_admin
from app.settings import Settings, get_settings

def legacy_readonly_reason(settings):
    if settings.material_mutations_enabled and settings.material_storage_upload_enabled:
        return "新しい資料管理画面で差し替え・削除を行ってください。従来の受付履歴はここで確認できます。"
    if settings.material_registration_enabled:
        return "この画面では従来の受付履歴を確認できます。RAG検索への登録は「資料管理」から行ってください。"
    return ""


def legacy_writer_available(request: Request, settings: Settings = Depends(get_settings)):
    if request.method == "POST" and (reason := legacy_readonly_reason(settings)):
        raise HTTPException(409, reason)


router = APIRouter(prefix="/api/admin/rag-versions", tags=["資料管理"],
                   dependencies=[Depends(require_admin), Depends(legacy_writer_available), Depends(material_write_window)])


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
    action: Literal["next", "continue", "restore", "cancel", "park", "recall"]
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


@router.post("/start", status_code=202)
def start(body: Confirm, admin: AdminIdentity = Depends(require_admin), key=Depends(command_key), svc=Depends(service)):
    return checked(svc.enqueue, "replace", body.model_dump(), admin.email, key)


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
def activity(admin: AdminIdentity = Depends(require_admin), svc=Depends(service), settings: Settings = Depends(get_settings)):
    return checked(svc.activity, admin.email, legacy_readonly_reason(settings))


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

def upload_service():
    return MaterialUploads()


def upload_target(library: str):
    if library not in LIBRARIES:
        raise HTTPException(404, "対象外のライブラリです")
    return LIBRARIES[library]


@router.get("/{library}/documents")
def documents(page_token: str = Query(default="", max_length=4096),
              target=Depends(upload_target), uploads=Depends(upload_service)):
    return checked(uploads.list, target, page_token)


@router.post("/{library}/documents/{old_id}/upload")
async def upload(request: Request, old_id: str = Path(pattern=DOCUMENT_ID),
                 filename: str = Query(min_length=1, max_length=255),
                 version: str = Query(pattern=r"^[a-f0-9]{64}$"),
                 target=Depends(upload_target), uploads=Depends(upload_service), svc=Depends(service)):
    if request.headers.get("content-type", "").lower() != "application/octet-stream":
        raise HTTPException(415, "ファイルを選択し直してください")
    checked(uploaded_filename, filename)
    too_large = HTTPException(413, "30 MiB 以下のファイルを選択してください")
    length = request.headers.get("content-length")
    if length and (len(length) > 12 or not length.isdecimal() or int(length) > MAX_UPLOAD_BYTES):
        raise too_large
    with BytesIO() as buffer:
        async for chunk in request.stream():
            if buffer.tell() + len(chunk) > MAX_UPLOAD_BYTES:
                raise too_large
            buffer.write(chunk)
        data = buffer.getvalue()

    def prepare():
        svc.require_ready()
        svc.journal.require_upload_open(target.id)
        return uploads.prepare(target, old_id, version, filename, data)
    return await run_in_threadpool(checked, prepare)
