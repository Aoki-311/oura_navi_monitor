"""Opaque management references scoped to the authenticated administrator."""
from base64 import urlsafe_b64decode, urlsafe_b64encode

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESSIV
from fastapi import Depends, HTTPException

from app.dependencies import get_user_directory_repository
from app.security.auth import AdminIdentity, require_admin


class ManagementRefs:
    def __init__(self, key: bytes, actor: str):
        self.cipher = AESSIV(key)
        self.context = [b"monitor-management-ref-v1", actor.encode("utf-8")]

    def encode(self, document_id: str) -> str:
        if not document_id:
            return ""
        sealed = self.cipher.encrypt(document_id.encode("utf-8"), self.context)
        return "mg1_" + urlsafe_b64encode(sealed).rstrip(b"=").decode("ascii")

    def resolve(self, reference: str) -> str:
        try:
            if not reference.startswith("mg1_") or len(reference) > 2048:
                raise ValueError
            value = reference[4:]
            sealed = urlsafe_b64decode(value + "=" * (-len(value) % 4))
            if urlsafe_b64encode(sealed).rstrip(b"=").decode("ascii") != value:
                raise ValueError
            document_id = self.cipher.decrypt(sealed, self.context).decode("utf-8")
            if not document_id or "/" in document_id:
                raise ValueError
        except (InvalidTag, ValueError):
            raise HTTPException(status_code=404, detail="ユーザーが見つかりません。") from None
        return document_id


def management_key(directory=Depends(get_user_directory_repository)) -> bytes:
    try:
        return directory.management_reference_key
    except Exception:
        raise HTTPException(status_code=503, detail="ユーザー管理の設定を取得できません。") from None


def management_refs(admin: AdminIdentity = Depends(require_admin), key: bytes = Depends(management_key)) -> ManagementRefs:
    return ManagementRefs(key, admin.email)
