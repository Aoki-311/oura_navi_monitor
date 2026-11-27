from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache

import jwt

from fastapi import Depends, Header, HTTPException

from app.settings import Settings, get_settings

_GOOGLE_ACCOUNT_PREFIX = "accounts.google.com:"


@dataclass(frozen=True)
class AdminIdentity:
    email: str
    source: str
    verified: bool


def _normalize_email(value: str) -> str:
    text = str(value or "").strip().lower()
    if text.startswith(_GOOGLE_ACCOUNT_PREFIX):
        text = text[len(_GOOGLE_ACCOUNT_PREFIX) :]
    return text


IAP_ISSUER = "https://cloud.google.com/iap"
IAP_KEYS = "https://www.gstatic.com/iap/verify/public_key-jwk"


@lru_cache(maxsize=1)
def iap_keys() -> jwt.PyJWKClient:
    # The key set is cached and refreshed on rotation; validate every assertion.
    return jwt.PyJWKClient(IAP_KEYS, timeout=5)


def signed_email(assertion: str, audience: str, keys: jwt.PyJWKClient) -> str:
    if not audience:
        raise HTTPException(status_code=503, detail="Monitor IAP audience is not configured")
    try:
        key = keys.get_signing_key_from_jwt(assertion).key
        claims = jwt.decode(
            assertion, key, algorithms=["ES256"], audience=audience, issuer=IAP_ISSUER,
            leeway=30, options={"require": ["iss", "sub", "email", "iat", "exp", "aud"], "strict_aud": True},
        )
    except jwt.PyJWKClientConnectionError as exc:
        raise HTTPException(status_code=503, detail="IAP signing keys temporarily unavailable") from exc
    except jwt.PyJWTError as exc:
        raise HTTPException(status_code=401, detail="invalid IAP assertion") from exc
    if not isinstance(claims["sub"], str) or not claims["sub"].strip() or not isinstance(claims["email"], str):
        raise HTTPException(status_code=401, detail="incomplete IAP identity")
    email = _normalize_email(claims["email"])
    if not email:
        raise HTTPException(status_code=401, detail="IAP email missing")
    return email


def require_admin(
    x_goog_iap_jwt_assertion: str = Header(default=""),
    x_monitor_admin_email: str = Header(default=""),
    settings: Settings = Depends(get_settings),
    keys: jwt.PyJWKClient = Depends(iap_keys),
) -> AdminIdentity:
    allowlist = settings.admin_allowlist
    if not allowlist:
        raise HTTPException(status_code=500, detail="admin allowlist is empty")
    if x_goog_iap_jwt_assertion:
        email = signed_email(x_goog_iap_jwt_assertion, settings.monitor_iap_audience.strip(), keys)
        source = "iap"
    elif settings.monitor_allow_unverified_local and not os.environ.get("K_SERVICE"):
        email = _normalize_email(x_monitor_admin_email)
        if not email:
            raise HTTPException(status_code=401, detail="admin identity missing")
        source = "local_header"
    else:
        raise HTTPException(status_code=401, detail="signed IAP identity required")
    if email not in allowlist:
        raise HTTPException(status_code=403, detail="admin not allowed")
    return AdminIdentity(email=email, source=source, verified=source == "iap")
