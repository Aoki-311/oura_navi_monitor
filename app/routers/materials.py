"""Administrator endpoints for the Monitor materials tab."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from hashlib import sha256
from io import BytesIO
import logging
from threading import BoundedSemaphore
from urllib.parse import quote
from uuid import UUID
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator
from starlette.concurrency import run_in_threadpool

from app.dependencies import get_user_directory_repository
from app.domain.material_paths import comparison_path
from app.domain.rag_versions import VersionConflict

from app.repositories.material_catalog import CATALOG, CLOUD_ERRORS, MaterialCatalog, business_file
from app.security.auth import require_admin
from app.services.material_release_window import material_release_reason, material_write_window
from app.services.material_registrations import MaterialRegistrations
from app.services.material_registration_ingress import registration_access_reason
from app.repositories.rag_worker import JobAccessDenied
from app.services.material_registration_driver import JobServiceUnavailable, mutation_driver, registration_driver
from app.services.material_mutations import MaterialMutations, MutationPlan
from app.services.material_upload_batches import MAX_FILES, MaterialUploadBatches, StoredOwner, UploadIssue, UploadPlan
from app.services.rag_uploads import MAX_UPLOAD_BYTES
from app.settings import Settings, get_settings


router = APIRouter(prefix="/api/admin/materials", tags=["資料管理"], dependencies=[Depends(require_admin), Depends(material_write_window)])
BU = Literal["lcs", "misw"]


@lru_cache(maxsize=1)
def material_catalog():
    return MaterialCatalog()


def selected_library(library: str, bu: BU):
    lib = CATALOG.get(library)
    if lib is None or lib.bu != bu:
        raise HTTPException(404, "選択したBUにこのライブラリはありません。")
    return lib


@router.get("/libraries")
def libraries(bu: BU, settings: Settings = Depends(get_settings), driver=Depends(registration_driver),
              access_reason: str = Depends(registration_access_reason), release_reason: str = Depends(material_release_reason)):
    access_reason = release_reason or access_reason
    uploads = settings.material_storage_upload_enabled and not access_reason
    registration = settings.material_registration_enabled and not access_reason
    configured_mutations = settings.material_mutations_enabled and settings.material_storage_upload_enabled
    can_mutate = configured_mutations and not access_reason
    return {"libraries": [asdict(lib) for lib in CATALOG.values() if lib.bu == bu],
            "uploadEnabled": uploads, "registrationReadOnlyReason": access_reason,
            "registrationEnabled": uploads and registration, "existingRegistrationEnabled": registration,
            "registrationBackground": driver.background,
            "mutationEnabled": can_mutate, "directoryStatusEnabled": configured_mutations or settings.material_registration_enabled,
            "mutationBackground": driver.background,
            "maxFileBytes": MAX_UPLOAD_BYTES, "maxFiles": MAX_FILES}


def material_uploads(settings: Settings = Depends(get_settings)):
    return MaterialUploadBatches(allow_replacement_uploads=settings.material_mutations_enabled)


def material_registrations(settings: Settings = Depends(get_settings)):
    return MaterialRegistrations(originals_only=not settings.material_storage_upload_enabled,
                                 allow_replacement_uploads=settings.material_mutations_enabled, catalog=material_catalog())


def material_mutations():
    return MaterialMutations()


def optional_user_directory():
    try:
        return get_user_directory_repository()
    except Exception:
        return None


def _build_actor_directory(settings: Settings, current_email: str, directory=None):
    """Map owner SHA-256 digests and emails to real unmasked operator names and emails."""
    hash_to_actor: dict[str, tuple[str, str]] = {}
    email_to_name: dict[str, str] = {}

    def register(email: str, name: str = ""):
        norm = str(email or "").strip().lower()
        if not norm:
            return
        clean_name = str(name or "").strip()
        if clean_name or norm not in email_to_name:
            email_to_name[norm] = clean_name or email_to_name.get(norm, "")
        digest_hex = sha256(norm.encode()).hexdigest()
        existing_name = hash_to_actor.get(digest_hex, ("", norm))[0]
        hash_to_actor[digest_hex] = (clean_name or existing_name, norm)

    if directory is not None:
        try:
            for user in directory.list_users(include_inactive=True, include_deleted=True):
                register(user.get("email") or "", user.get("name") or "")
        except Exception as exc:
            logging.getLogger(__name__).warning("recent-updates actor directory lookup skipped (%s)", type(exc).__name__)
    for email in settings.admin_allowlist:
        register(email)
    register(current_email)

    def resolve(owner_or_email):
        if isinstance(owner_or_email, StoredOwner):
            return hash_to_actor.get(owner_or_email.digest, ("", ""))
        norm = str(owner_or_email or "").strip().lower()
        if not norm:
            return ("", "")
        if len(norm) == 64 and all(c in "0123456789abcdef" for c in norm) and "@" not in norm:
            return hash_to_actor.get(norm, ("", ""))
        return (email_to_name.get(norm, ""), norm)

    return resolve


JST = timezone(timedelta(hours=9))


def _parse_jst_date_bounds(start_date: str | None, end_date: str | None) -> tuple[datetime | None, datetime | None]:
    start_dt = None
    end_dt = None
    if start_date:
        try:
            y, m, d = (int(part) for part in start_date.split("-"))
            start_dt = datetime(y, m, d, 0, 0, 0, tzinfo=JST).astimezone(timezone.utc)
        except ValueError as exc:
            raise HTTPException(400, "開始日の形式を確認してください。") from exc
    if end_date:
        try:
            y, m, d = (int(part) for part in end_date.split("-"))
            end_dt = (datetime(y, m, d, 0, 0, 0, tzinfo=JST) + timedelta(days=1)).astimezone(timezone.utc)
        except ValueError as exc:
            raise HTTPException(400, "終了日の形式を確認してください。") from exc
    if start_dt and end_dt and start_dt >= end_dt:
        raise HTTPException(400, "開始日は終了日以前の日付を指定してください。")
    return start_dt, end_dt


def _parse_iso_utc(value: str | None) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _in_date_range(value: str | None, start_dt: datetime | None, end_dt: datetime | None) -> bool:
    if start_dt is None and end_dt is None:
        return True
    dt = _parse_iso_utc(value)
    if dt is None:
        return False
    if start_dt is not None and dt < start_dt:
        return False
    if end_dt is not None and dt >= end_dt:
        return False
    return True


def _collect_summaries(list_page, list_key: str, *, max_items: int, max_pages: int,
                       start_dt: datetime | None, end_dt: datetime | None, early_stop_grace_days: int = 0):
    """Collect reverse-chronological receipt summaries, skipping out-of-range dates without reading bodies."""
    matched = []
    cursor = ""
    seen_cursors = set()
    stop_before = (start_dt - timedelta(days=early_stop_grace_days)) if start_dt is not None else None
    for _ in range(max_pages):
        page = list_page(cursor)
        rows = page.get(list_key, [])
        stop = False
        for row in rows:
            dt = _parse_iso_utc(row.get("updatedAt"))
            if stop_before is not None and dt is not None and dt < stop_before:
                stop = True
                break
            if end_dt is not None and dt is not None and dt >= end_dt:
                continue
            if start_dt is not None and dt is not None and dt < start_dt and early_stop_grace_days == 0:
                continue
            matched.append(row)
            if len(matched) >= max_items:
                stop = True
                break
        if stop:
            break
        cursor = page.get("nextPageToken") or ""
        if not cursor or cursor in seen_cursors:
            break
        seen_cursors.add(cursor)
    return matched


@router.get("/recent-updates")
def recent_updates(bu: BU,
                   start_date: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
                   end_date: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
                   settings: Settings = Depends(get_settings), admin=Depends(require_admin),
                   catalog=Depends(material_catalog), uploads=Depends(material_uploads),
                   registrations=Depends(material_registrations), mutations=Depends(material_mutations),
                   directory=Depends(optional_user_directory)):
    """Aggregate recent upload, registration and deletion history across all admins and libraries in one BU."""
    log = logging.getLogger(__name__)
    start_dt, end_dt = _parse_jst_date_bounds(start_date, end_date)
    date_filtered = start_dt is not None or end_dt is not None
    per_source_limit = 40 if date_filtered else 8
    max_pages = 5 if date_filtered else 1
    libs = [lib for lib in CATALOG.values() if lib.bu == bu]
    actor = admin.email
    current_digest = sha256(actor.strip().lower().encode()).hexdigest()
    resolve_actor = _build_actor_directory(settings, actor, directory)

    def collect_library(lib):
        items = []
        list_owners = getattr(catalog, "list_owners", None)
        discovered = list(list_owners(lib)) if callable(list_owners) else []
        if discovered:
            owners = [actor] + [StoredOwner(d) for d in dict.fromkeys(discovered) if d != current_digest]
        else:
            owners = [actor]

        read_reg = getattr(registrations, "get_stored", None)
        read_mut = getattr(mutations, "get_stored", None)

        for owner in owners:
            actor_name, actor_email = resolve_actor(owner)
            if settings.material_storage_upload_enabled:
                try:
                    batches = _collect_summaries(
                        lambda c: uploads.list(lib, owner, c), "batches",
                        max_items=per_source_limit, max_pages=max_pages,
                        start_dt=start_dt, end_dt=end_dt, early_stop_grace_days=2 if date_filtered else 0,
                    )
                    for summary in batches:
                        bid = summary.get("batchId")
                        if not bid:
                            continue
                        try:
                            batch = uploads.get(lib, owner, UUID(bid))
                        except Exception:
                            continue
                        reg = None
                        if settings.material_registration_enabled and batch.get("state") == "awaiting_confirmation":
                            try:
                                reg = (read_reg(lib, owner, UUID(bid)) if callable(read_reg)
                                       else registrations.get(lib, owner, UUID(bid), read_only=True))
                            except Exception:
                                reg = None
                        updated_at = (reg or {}).get("updatedAt") or batch.get("updatedAt") or summary.get("updatedAt") or ""
                        if date_filtered and not _in_date_range(updated_at, start_dt, end_dt):
                            continue
                        reg_by_id = {f.get("fileId"): f for f in (reg or {}).get("files", [])}
                        files_out = []
                        for f in batch.get("files", []):
                            rf = reg_by_id.get(f.get("fileId"))
                            st = rf.get("status") if rf and reg.get("state") != "not_started" else f.get("status", "pending")
                            err = (rf.get("error") if rf else "") or f.get("error") or ""
                            p = f.get("targetPath") or ""
                            files_out.append({"path": p, "name": p.rsplit("/", 1)[-1], "status": st, "error": err})
                        reg_state = (reg or {}).get("state")
                        if reg_state == "completed":
                            overall = "completed"
                        elif reg_state in {"preparing", "importing", "verifying"}:
                            overall = "running"
                        elif reg_state == "failed":
                            overall = "failed"
                        elif batch.get("state") == "awaiting_confirmation":
                            overall = "waiting"
                        elif batch.get("state") == "closed":
                            overall = "closed"
                        else:
                            overall = "running"
                        items.append({
                            "id": f"upload:{bid}",
                            "updatedAt": updated_at,
                            "libraryId": lib.id,
                            "libraryFolder": lib.folder,
                            "action": "add",
                            "state": overall,
                            "actorName": actor_name,
                            "actorEmail": actor_email,
                            "fileCount": len(files_out),
                            "files": files_out,
                        })
                except Exception as exc:
                    log.warning("recent-updates upload scan failed for %s (%s)", lib.id, type(exc).__name__)
            if settings.material_registration_enabled:
                try:
                    receipts = _collect_summaries(
                        lambda c: registrations.list_existing(lib, owner, c), "receipts",
                        max_items=per_source_limit, max_pages=max_pages,
                        start_dt=start_dt, end_dt=end_dt,
                    )
                    for summary in receipts:
                        bid = summary.get("batchId")
                        if not bid:
                            continue
                        try:
                            rec = (read_reg(lib, owner, UUID(bid), existing_only=True) if callable(read_reg)
                                   else registrations.get(lib, owner, UUID(bid), existing_only=True, read_only=True))
                        except Exception:
                            continue
                        updated_at = rec.get("updatedAt") or summary.get("updatedAt") or ""
                        if date_filtered and not _in_date_range(updated_at, start_dt, end_dt):
                            continue
                        files_out = [
                            {"path": f.get("path", ""), "name": f.get("path", "").rsplit("/", 1)[-1],
                             "status": f.get("status", "queued"), "error": f.get("error") or ""}
                            for f in rec.get("files", [])
                        ]
                        st = rec.get("state", "preparing")
                        overall = "completed" if st == "completed" else "failed" if st == "failed" else "running"
                        items.append({
                            "id": f"existing:{bid}",
                            "updatedAt": updated_at,
                            "libraryId": lib.id,
                            "libraryFolder": lib.folder,
                            "action": "register",
                            "state": overall,
                            "actorName": actor_name,
                            "actorEmail": actor_email,
                            "fileCount": len(files_out),
                            "files": files_out,
                        })
                except Exception as exc:
                    log.warning("recent-updates existing scan failed for %s (%s)", lib.id, type(exc).__name__)
            if settings.material_storage_upload_enabled and settings.material_mutations_enabled:
                try:
                    ops = _collect_summaries(
                        lambda c: mutations.list(lib, owner, c), "operations",
                        max_items=per_source_limit, max_pages=max_pages,
                        start_dt=start_dt, end_dt=end_dt,
                    )
                    for summary in ops:
                        oid = summary.get("operationId")
                        if not oid:
                            continue
                        try:
                            rec = read_mut(lib, owner, UUID(oid)) if callable(read_mut) else mutations.get(lib, owner, UUID(oid))
                        except Exception:
                            continue
                        updated_at = rec.get("updatedAt") or summary.get("updatedAt") or ""
                        if date_filtered and not _in_date_range(updated_at, start_dt, end_dt):
                            continue
                        files_out = [
                            {"path": f.get("path", ""), "name": f.get("path", "").rsplit("/", 1)[-1],
                             "status": "deleted" if rec.get("action") == "delete" and f.get("status") == "completed" else f.get("status", "running"),
                             "error": f.get("error") or ""}
                            for f in rec.get("files", [])
                        ]
                        st = rec.get("state", "running")
                        overall = "completed" if st in {"completed", "restored"} else "failed" if st == "failed" else "running"
                        items.append({
                            "id": f"mutation:{oid}",
                            "updatedAt": updated_at,
                            "libraryId": lib.id,
                            "libraryFolder": lib.folder,
                            "action": rec.get("action", "delete"),
                            "state": overall,
                            "actorName": actor_name,
                            "actorEmail": actor_email,
                            "fileCount": len(files_out),
                            "files": files_out,
                        })
                except Exception as exc:
                    log.warning("recent-updates mutation scan failed for %s (%s)", lib.id, type(exc).__name__)
        if settings.material_storage_upload_enabled and settings.material_mutations_enabled:
            gcs_limit = 40 if date_filtered else 15
            try:
                gcs_rows = (
                    catalog.list_gcs_deletes(lib, limit=gcs_limit, start_dt=start_dt, end_dt=end_dt)
                    if date_filtered else catalog.list_gcs_deletes(lib, limit=gcs_limit)
                )
            except TypeError:
                gcs_rows = catalog.list_gcs_deletes(lib, limit=gcs_limit)
            for rec in gcs_rows:
                updated_at = rec.get("updatedAt", "")
                if date_filtered and not _in_date_range(updated_at, start_dt, end_dt):
                    continue
                del_name, del_email = resolve_actor(rec.get("actor") or "")
                items.append({
                    "id": f"gcs-delete:{rec.get('id', '')}",
                    "updatedAt": updated_at,
                    "libraryId": lib.id,
                    "libraryFolder": lib.folder,
                    "action": "delete",
                    "state": rec.get("state", "completed"),
                    "actorName": del_name,
                    "actorEmail": del_email,
                    "fileCount": len(rec.get("files", [])),
                    "files": rec.get("files", []),
                })
        return items

    entries = []
    if libs:
        with ThreadPoolExecutor(max_workers=min(5, len(libs))) as pool:
            for chunk in pool.map(collect_library, libs):
                entries.extend(chunk)
    entries.sort(key=lambda row: row.get("updatedAt") or "", reverse=True)
    max_entries = 200 if date_filtered else 80
    return {"bu": bu, "entries": entries[:max_entries]}


@router.get("/{library}/folders")
def folders(prefix: str = Query(default="", max_length=1024), page_token: str = Query(default="", max_length=4096),
            lib=Depends(selected_library), catalog=Depends(material_catalog)):
    try:
        return catalog.folders(lib, prefix or lib.folder, page_token)
    except ValueError as exc:
        raise HTTPException(400, "対象ライブラリのフォルダを指定してください。") from exc
    except CLOUD_ERRORS as exc:
        raise HTTPException(503, "Cloud Storage のフォルダを読み込めません。再試行してください。") from exc


@router.get("/{library}/search")
def search_library_files(q: str = Query(min_length=1, max_length=256),
                         lib=Depends(selected_library), catalog=Depends(material_catalog)):
    if not q.strip():
        raise HTTPException(400, "検索キーワードを入力してください。")
    try:
        return catalog.search_files(lib, q)
    except CLOUD_ERRORS as exc:
        raise HTTPException(503, "ライブラリ内の資料を検索できません。再試行してください。") from exc


@router.get("/{library}/content")
def file_content(path: str = Query(min_length=1, max_length=1024), download: bool = False,
                 lib=Depends(selected_library), catalog=Depends(material_catalog)):
    try:
        content_type, content_length, chunks = catalog.read_content(lib, path)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except CLOUD_ERRORS as exc:
        raise HTTPException(503, "Cloud Storage から原本を読み込めません。再試行してください。") from exc
    basename = path.rsplit("/", 1)[-1]
    ext = basename.rsplit(".", 1)[-1].lower() if "." in basename else ""
    disposition = "inline" if (not download and ext in {"pdf", "txt"}) else "attachment"
    fallback = f"download.{ext}" if ext and ext.isascii() and ext.isalnum() else "download"
    headers = {
        "Content-Disposition": f'{disposition}; filename="{fallback}"; filename*=UTF-8\'\'{quote(basename, safe="")}',
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "no-store",
    }
    if disposition == "inline":
        headers["Content-Security-Policy"] = "sandbox"
    if content_length and str(content_length).isdecimal():
        headers["Content-Length"] = str(content_length)
    return StreamingResponse(chunks, media_type=content_type, headers=headers)


@router.get("/{library}/lookup")
def lookup(q: str = Query(min_length=1, max_length=1150), action: Literal["delete", "replace"] | None = None,
           settings: Settings = Depends(get_settings),
           lib=Depends(selected_library), catalog=Depends(material_catalog)):
    if not q.strip():
        raise HTTPException(400, "旧ファイル名を入力してください。")
    try:
        if settings.material_mutations_enabled:
            # An administrator may look up the same filename immediately after a
            # verified cutover. Resolve the newly indexed identity on this request.
            if action == "delete":
                return catalog.lookup(lib, q, fresh=True, for_delete=True)
            return catalog.lookup(lib, q, fresh=True)
        return catalog.lookup(lib, q)
    except CLOUD_ERRORS as exc:
        raise HTTPException(503, "原本と検索登録を照合できません。再試行してください。") from exc


def require_compatible_ingress(reason: str = Depends(registration_access_reason)):
    if reason:
        raise HTTPException(503, reason)


def storage_enabled(settings: Settings = Depends(get_settings), _=Depends(require_compatible_ingress)):
    if not settings.material_storage_upload_enabled:
        raise HTTPException(403, "この環境では原本のアップロードを利用できません。")


# Two maximum-size files plus HTTP encoding fit alongside the normal dashboard.
# Reject excess concurrent transfers before accumulating their bodies in memory.
_upload_slots = BoundedSemaphore(2)


def upload_slot():
    if not _upload_slots.acquire(blocking=False):
        raise HTTPException(429, "ほかのファイルを保存中です。少し待ってから再試行してください。")
    try:
        yield
    finally:
        _upload_slots.release()


def storage_result(operation, *args, **kwargs):
    try:
        return operation(*args, **kwargs)
    except UploadIssue as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    except VersionConflict as exc:
        raise HTTPException(400, str(exc)) from exc
    except CLOUD_ERRORS as exc:
        raise HTTPException(503, "Cloud Storage と通信できません。時間をおいて再試行してください。") from exc



def check_job_before_acceptance(driver, *, new_receipt=False):
    try:
        driver.ready()
    except JobAccessDenied:
        reason = "処理サービスを起動する権限がありません。管理者に設定の確認を依頼してください。"
    except (JobServiceUnavailable, *CLOUD_ERRORS):
        reason = "処理サービスに接続できません。少し時間をおいて再度お試しください。"
    except VersionConflict as exc:
        reason = str(exc)
    else:
        return
    status = "この操作はまだ受け付けていません。" if new_receipt else "現在の受付はそのまま残っています。"
    # The caller is already authenticated. A runtime IAM failure must not sign the administrator out.
    raise HTTPException(503, status + reason)


@router.get("/{library}/uploads", dependencies=[Depends(storage_enabled)])
def upload_history(page_token: str = Query(default="", max_length=2048), lib=Depends(selected_library),
                   admin=Depends(require_admin), service=Depends(material_uploads)):
    return storage_result(service.list, lib, admin.email, page_token)


@router.post("/{library}/uploads", dependencies=[Depends(storage_enabled)])
def create_upload(body: UploadPlan, lib=Depends(selected_library),
                  admin=Depends(require_admin), service=Depends(material_uploads)):
    return storage_result(service.create, lib, admin.email, body)


@router.get("/{library}/uploads/{batch_id}", dependencies=[Depends(storage_enabled)])
def upload_state(batch_id: UUID, lib=Depends(selected_library),
                 admin=Depends(require_admin), service=Depends(material_uploads)):
    return storage_result(service.get, lib, admin.email, batch_id)


@router.put("/{library}/uploads/{batch_id}/files/{file_id}", dependencies=[Depends(storage_enabled), Depends(upload_slot)])
async def upload_bytes(request: Request, batch_id: UUID, file_id: UUID, lib=Depends(selected_library),
                       admin=Depends(require_admin), service=Depends(material_uploads)):
    if request.headers.get("content-type", "").lower() != "application/octet-stream":
        raise HTTPException(415, "アップロードするファイルを選び直してください。")
    length = request.headers.get("content-length")
    if length and (len(length) > 12 or not length.isdecimal() or int(length) > MAX_UPLOAD_BYTES):
        raise HTTPException(413, "30 MiB 以下のファイルを選択してください。")
    with BytesIO() as buffer:
        async for chunk in request.stream():
            if buffer.tell() + len(chunk) > MAX_UPLOAD_BYTES:
                raise HTTPException(413, "30 MiB 以下のファイルを選択してください。")
            buffer.write(chunk)
        return await run_in_threadpool(storage_result, service.put, lib, admin.email, batch_id, file_id,
                                       buffer.getvalue())



@router.post("/{library}/uploads/{batch_id}/files/{file_id}/exclude", dependencies=[Depends(storage_enabled)])
def exclude_file(batch_id: UUID, file_id: UUID, lib=Depends(selected_library),
                 admin=Depends(require_admin), service=Depends(material_uploads)):
    return storage_result(service.exclude, lib, admin.email, batch_id, file_id)


def registration_enabled(settings: Settings = Depends(get_settings), _=Depends(require_compatible_ingress)):
    if not settings.material_registration_enabled:
        raise HTTPException(403, "この環境では RAG検索への登録を利用できません。")


def directory_status_enabled(settings: Settings = Depends(get_settings)):
    if not (settings.material_registration_enabled or
            (settings.material_mutations_enabled and settings.material_storage_upload_enabled)):
        raise HTTPException(403, "この環境では資料の処理状況を表示できません。")


class ConfirmRegistration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: StrictBool
    fileIds: list[UUID] = Field(min_length=1, max_length=MAX_FILES)


class AdvanceRegistration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    retry: StrictBool = False
    dispatchToken: Literal["received"] | UUID | None = None

    @model_validator(mode="after")
    def separate_business_and_dispatch_retry(self):
        if self.retry and self.dispatchToken is not None:
            raise ValueError("ファイルの再試行と起動の再開は別々に選択してください。")
        return self


class OriginalVersion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(min_length=1, max_length=1024)
    generation: str = Field(pattern=r"^[1-9][0-9]{0,19}$")


class ConfirmOriginals(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmed: StrictBool
    batchId: UUID
    files: list[OriginalVersion] = Field(min_length=1, max_length=MAX_FILES)


class DirectoryStatusRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prefix: str = Field(min_length=1, max_length=1024)
    files: list[OriginalVersion] = Field(min_length=1, max_length=100)


@router.post("/{library}/originals/status", dependencies=[Depends(directory_status_enabled)])
def original_statuses(body: DirectoryStatusRequest, lib=Depends(selected_library), catalog=Depends(material_catalog)):
    try:
        return storage_result(catalog.original_statuses, lib, body.prefix, [f.model_dump() for f in body.files])
    except ValueError as exc:
        raise HTTPException(400, "同じフォルダ内の原本を指定してください。") from exc


@router.get("/{library}/originals", dependencies=[Depends(directory_status_enabled)])
def original_folder(prefix: str = Query(default="", max_length=1024), page_token: str = Query(default="", max_length=4096),
                    lib=Depends(selected_library), catalog=Depends(material_catalog)):
    try:
        return storage_result(catalog.originals, lib, prefix or lib.folder, page_token)
    except ValueError as exc:
        raise HTTPException(400, "選択したライブラリ内のフォルダを指定してください。") from exc


ORIGINAL_REGISTRATIONS = "/{library}/original-registrations"


@router.get(ORIGINAL_REGISTRATIONS, dependencies=[Depends(registration_enabled)])
def original_registrations(page_token: str = Query(default="", max_length=2048), lib=Depends(selected_library),
                           admin=Depends(require_admin), service=Depends(material_registrations)):
    try:
        return storage_result(service.list_existing, lib, admin.email, page_token)
    except ValueError as exc:
        raise HTTPException(400, "受付履歴を開き直してください。") from exc


def dispatch_confirmed(service, driver, lib, actor, batch, record, created):
    # A crash may fall between committing consent and :run. An explicit repeat
    # confirmation can deliver that same receipt; reserve_dispatch fences launches.
    if not created and record.get("dispatch", {}).get("state") != "received":
        return record
    return storage_result(driver.dispatch, service, lib, actor, batch, record, confirmed=True)


@router.post(ORIGINAL_REGISTRATIONS, dependencies=[Depends(registration_enabled)])
def register_originals(body: ConfirmOriginals, lib=Depends(selected_library), admin=Depends(require_admin),
                       service=Depends(material_registrations), driver=Depends(registration_driver)):
    if not body.confirmed:
        raise HTTPException(400, "対象のライブラリと原本を確認してから登録してください。")
    if any(not business_file(lib, item.path) or len(item.path.encode()) > 1024 for item in body.files):
        raise HTTPException(400, "選択したライブラリ内の原本を指定してください。")
    if len({comparison_path(item.path) for item in body.files}) != len(body.files):
        raise HTTPException(409, "同じ保存先の原本が複数回選択されています。")
    record, created = storage_result(service.confirm_existing, lib, admin.email, body.batchId,
                                     [item.model_dump() for item in body.files],
                                     before_accept=lambda: check_job_before_acceptance(driver, new_receipt=True))
    return dispatch_confirmed(service, driver, lib, admin.email, body.batchId, record, created)


REGISTER = "/{library}/uploads/{batch_id}/registration"


@router.get(REGISTER, dependencies=[Depends(registration_enabled)])
def registration_status(batch_id: UUID, existing_only: bool = False, lib=Depends(selected_library), admin=Depends(require_admin),
                        service=Depends(material_registrations)):
    return storage_result(service.get, lib, admin.email, batch_id, existing_only=existing_only, read_only=True)


@router.post(REGISTER, dependencies=[Depends(storage_enabled), Depends(registration_enabled)])
def confirm_registration(body: ConfirmRegistration, batch_id: UUID, lib=Depends(selected_library),
                         admin=Depends(require_admin), service=Depends(material_registrations),
                         driver=Depends(registration_driver), settings: Settings = Depends(get_settings)):
    if not body.confirm:
        raise HTTPException(400, "登録するファイルを確認してください。")
    record, created = storage_result(service.accept_once, lib, admin.email, batch_id, body.fileIds,
                                     before_accept=lambda: check_job_before_acceptance(driver, new_receipt=True),
                                     allow_new_replacement=False)
    return dispatch_confirmed(service, driver, lib, admin.email, batch_id, record, created)


@router.post(REGISTER + "/advance", dependencies=[Depends(registration_enabled)])
def advance_registration(body: AdvanceRegistration, batch_id: UUID, lib=Depends(selected_library),
                         admin=Depends(require_admin), service=Depends(material_registrations),
                         driver=Depends(registration_driver)):
    record = storage_result(service.get, lib, admin.email, batch_id)
    if record["state"] == "not_started":
        raise HTTPException(409, "RAG検索への登録を確認してから続けてください。")
    if body.retry and driver.background:
        if record["state"] != "failed" or not record["retryable"]:
            return record
        check_job_before_acceptance(driver)
        record, changed = storage_result(service.retry_once, lib, admin.email, batch_id)
        if not changed:
            return record
        return storage_result(driver.dispatch, service, lib, admin.email, batch_id, record)
    launch = {"dispatch_token": str(body.dispatchToken)} if body.dispatchToken is not None else {}
    return storage_result(driver.dispatch, service, lib, admin.email, batch_id, record, retry=body.retry, **launch)


def mutations_enabled(settings: Settings = Depends(get_settings), _=Depends(require_compatible_ingress)):
    if not (settings.material_storage_upload_enabled and settings.material_mutations_enabled):
        raise HTTPException(403, "この環境では資料の削除を利用できません。")


MUTATIONS = "/{library}/mutations"


class RecoverMutationFile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["reselect", "restore", "correct", "retain"]
    token: str = Field(pattern=r"^[0-9a-f]{64}$", max_length=64)
    batchId: UUID | None = None
    uploadFileId: UUID | None = None

    @model_validator(mode="after")
    def validate_upload(self):
        if self.action == "correct":
            if self.batchId is None or self.uploadFileId is None:
                raise ValueError("修正ファイルのアップロードを完了してください。")
        elif self.batchId is not None or self.uploadFileId is not None:
            raise ValueError("この操作では修正ファイルを指定できません。")
        return self


@router.post(MUTATIONS + "/{operation_id}/files/{file_id}/recover", dependencies=[Depends(mutations_enabled)])
def recover_mutation_file(operation_id: UUID, file_id: UUID, body: RecoverMutationFile,
                          lib=Depends(selected_library), admin=Depends(require_admin),
                          service=Depends(material_mutations), driver=Depends(mutation_driver)):
    receipt, changed = storage_result(service.recover, lib, admin.email, operation_id, file_id,
                                     action=body.action, token=body.token, batch_id=body.batchId,
                                     upload_file_id=body.uploadFileId,
                                     before_accept=lambda: check_job_before_acceptance(driver))
    if not changed:
        return receipt
    return storage_result(driver.dispatch, service, lib, admin.email, operation_id, receipt, confirmed=True)


@router.get(MUTATIONS, dependencies=[Depends(mutations_enabled)])
def mutation_history(page_token: str = Query(default="", max_length=2048), lib=Depends(selected_library),
                     admin=Depends(require_admin), service=Depends(material_mutations)):
    return storage_result(service.list, lib, admin.email, page_token)


@router.get(MUTATIONS + "/{operation_id}", dependencies=[Depends(mutations_enabled)])
def mutation_status(operation_id: UUID, lib=Depends(selected_library), admin=Depends(require_admin),
                    service=Depends(material_mutations)):
    return storage_result(service.get, lib, admin.email, operation_id)


@router.post(MUTATIONS, dependencies=[Depends(mutations_enabled)])
def confirm_mutation(body: MutationPlan, lib=Depends(selected_library), admin=Depends(require_admin),
                     service=Depends(material_mutations), driver=Depends(mutation_driver)):
    if body.confirmed is not True:
        raise HTTPException(400, "対象の資料と操作内容を確認してください。")
    receipt, created = storage_result(service.create, lib, admin.email, body, before_accept=lambda: check_job_before_acceptance(driver, new_receipt=True))
    if not created:
        return receipt
    return storage_result(driver.dispatch, service, lib, admin.email, body.operationId, receipt, confirmed=True)


class ConfirmEditionMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmed: StrictBool
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")


@router.post(MUTATIONS + "/{operation_id}/files/{file_id}/confirm-metadata", dependencies=[Depends(mutations_enabled)])
def confirm_edition_metadata(operation_id: UUID, file_id: UUID, body: ConfirmEditionMetadata,
                             lib=Depends(selected_library), admin=Depends(require_admin),
                             service=Depends(material_mutations), driver=Depends(mutation_driver)):
    if not body.confirmed:
        raise HTTPException(400, "旧版と新版の登録内容をご確認ください。")
    receipt, changed = storage_result(service.confirm_metadata, lib, admin.email, operation_id, file_id, body.digest,
                                     before_accept=lambda: check_job_before_acceptance(driver))
    if not changed:
        return receipt
    return storage_result(driver.dispatch, service, lib, admin.email, operation_id, receipt)


class CreateFolderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    parent: str = Field(default="", max_length=1024)
    name: str = Field(min_length=1, max_length=255)


@router.post("/{library}/folders", dependencies=[Depends(storage_enabled)])
def create_folder_route(body: CreateFolderRequest, lib=Depends(selected_library), catalog=Depends(material_catalog)):
    try:
        return storage_result(catalog.create_folder, lib, body.parent or lib.folder, body.name)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


class DeletePreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    paths: list[str] = Field(default_factory=list, max_length=500)
    folders: list[str] = Field(default_factory=list, max_length=100)


class DeleteUnregisteredRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmed: StrictBool
    files: list[OriginalVersion] = Field(default_factory=list, max_length=500)
    emptyFolders: list[str] = Field(default_factory=list, max_length=100)


@router.post("/{library}/delete-preview", dependencies=[Depends(mutations_enabled)])
def preview_deletion(body: DeletePreviewRequest, lib=Depends(selected_library), catalog=Depends(material_catalog)):
    if not body.paths and not body.folders:
        raise HTTPException(400, "削除するファイルまたはフォルダを選択してください。")
    try:
        return storage_result(catalog.delete_preview, lib, body.paths, body.folders)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/{library}/delete-unregistered", dependencies=[Depends(mutations_enabled)])
def delete_unregistered_files(body: DeleteUnregisteredRequest, lib=Depends(selected_library),
                              admin=Depends(require_admin), catalog=Depends(material_catalog)):
    if not body.confirmed:
        raise HTTPException(400, "削除するファイルを確認してください。")
    if not body.files and not body.emptyFolders:
        raise HTTPException(400, "削除するファイルまたはフォルダを選択してください。")
    try:
        return storage_result(
            catalog.delete_unregistered, lib, admin.email,
            [f.model_dump() for f in body.files],
            empty_folders=body.emptyFolders,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post(MUTATIONS + "/{operation_id}/advance", dependencies=[Depends(mutations_enabled)])
def advance_mutation(operation_id: UUID, body: AdvanceRegistration, lib=Depends(selected_library),
                     admin=Depends(require_admin), service=Depends(material_mutations), driver=Depends(mutation_driver)):
    receipt = storage_result(service.get, lib, admin.email, operation_id)
    if receipt.get("observationOnly"):
        return receipt
    if body.retry:
        if receipt["state"] != "failed" or not receipt["retryable"]:
            return receipt
        check_job_before_acceptance(driver)
        receipt, changed = storage_result(service.retry_once, lib, admin.email, operation_id)
        if not changed:
            return receipt
    launch = {"dispatch_token": str(body.dispatchToken)} if body.dispatchToken is not None else {}
    return storage_result(driver.dispatch, service, lib, admin.email, operation_id, receipt, **launch)
