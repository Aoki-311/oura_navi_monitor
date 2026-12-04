"""Sanitized diagnostics for the operator and the persisted replacement receipt."""
from requests import HTTPError, RequestException
from google.api_core.exceptions import GoogleAPIError
from google.auth.exceptions import GoogleAuthError, TransportError

from app.domain.rag_versions import VersionConflict, VersionPending


def import_guidance(category):
    return {
        "permission": "管理者に資料庫と原本のアクセス権を確認してもらってください。",
        "material": "ファイルの形式と登録内容をご確認ください。",
        "temporary": "時間をおいて同じ受付から再試行してください。",
    }.get(category, "ファイルと資料庫の設定をご確認ください。")


def rpc_diagnostic(errors, failed_count=None):
    # Only enum values and counters may enter the receipt. Samples can contain
    # provider URLs, document contents, identities and other free text.
    codes = sorted({item["code"] for item in errors if isinstance(item, dict)
                    and type(item.get("code")) is int and 0 <= item["code"] <= 16})
    if any(code in (7, 16) for code in codes):
        category = "permission"
    elif any(code in (3, 5, 6, 9, 11, 15) for code in codes):
        category = "material"
    elif any(code in (1, 4, 8, 10, 13, 14) for code in codes):
        category = "temporary"
    else:
        category = "review"
    return {"category": category, "codes": codes, "sampleCount": len(errors),
            **({"failureCount": failed_count} if failed_count is not None else {})}


def exception_diagnostic(exc):
    http = None
    if isinstance(exc, HTTPError) and exc.response is not None:
        http = exc.response.status_code
    elif isinstance(exc, GoogleAPIError):
        http = getattr(exc, "code", None)
    if isinstance(exc, TransportError) or (isinstance(exc, GoogleAuthError) and exc.retryable):
        category = "temporary"
    elif isinstance(exc, GoogleAuthError) or http in (401, 403):
        category = "permission"
    elif isinstance(exc, VersionPending):
        category = "waiting"
    elif isinstance(exc, VersionConflict) or http in (400, 404, 409, 412, 422):
        category = "material"
    elif (http is None and isinstance(exc, (RequestException, ConnectionError, TimeoutError))) or http in (
        408, 429, 500, 502, 503, 504
    ):
        category = "temporary"
    else:
        category = "review"
    return {"category": category, **({"httpStatus": int(http)} if isinstance(http, int) else {})}
