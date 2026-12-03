"""Authenticated, read-only endpoints for the Monitor materials tab."""
from dataclasses import asdict
from functools import lru_cache
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query

from app.repositories.material_catalog import CATALOG, CLOUD_ERRORS, MaterialCatalog
from app.security.auth import require_admin


router = APIRouter(prefix="/api/admin/materials", tags=["資料管理"], dependencies=[Depends(require_admin)])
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
def libraries(bu: BU):
    return {"libraries": [asdict(lib) for lib in CATALOG.values() if lib.bu == bu]}


@router.get("/{library}/folders")
def folders(prefix: str = Query(default="", max_length=1024), page_token: str = Query(default="", max_length=4096),
            lib=Depends(selected_library), catalog=Depends(material_catalog)):
    try:
        return catalog.folders(lib, prefix or lib.folder, page_token)
    except ValueError as exc:
        raise HTTPException(400, "対象ライブラリのフォルダを指定してください。") from exc
    except CLOUD_ERRORS as exc:
        raise HTTPException(503, "Cloud Storage のフォルダを読み込めません。再試行してください。") from exc


@router.get("/{library}/lookup")
def lookup(q: str = Query(min_length=1, max_length=1150),
           lib=Depends(selected_library), catalog=Depends(material_catalog)):
    if not q.strip():
        raise HTTPException(400, "旧ファイル名を入力してください。")
    try:
        return catalog.lookup(lib, q)
    except CLOUD_ERRORS as exc:
        raise HTTPException(503, "原本と検索登録を照合できません。再試行してください。") from exc
