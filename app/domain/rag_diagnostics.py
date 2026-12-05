"""Sanitized diagnostics for the operator and the persisted replacement receipt."""
from requests import HTTPError, RequestException
from google.api_core.exceptions import GoogleAPIError
from google.auth.exceptions import GoogleAuthError, TransportError

from app.domain.rag_versions import VersionConflict, VersionPending


def parse_failure_guidance(mime_type):
    if mime_type == "application/pdf":
        return "PDFを読み取れませんでした。暗号化やパスワード保護の有無を確認し、保護されている場合は解除したPDFをご用意ください。"
    return "ファイルを読み取れませんでした。元のファイルを開けるか、ファイル形式が正しいかを確認してください。"


def import_parse_failure(samples, mime_type=""):
    """Recognize the source parser's diagnostic without exposing provider text."""
    if not isinstance(samples, list):
        return ""
    for sample in samples:
        if not isinstance(sample, dict) or sample.get("code") not in (3, 9, 15):
            continue
        message = sample.get("message")
        if not isinstance(message, str):
            continue
        message = message.strip().lower()
        # ImportDocuments wraps the same parser message returned by Document.indexStatus.
        if message.startswith("document("):
            _, separator, message = message.rpartition(") is imported but failed to process. the error is: ")
            if not separator:
                continue
        if message.startswith(("document parsing stage failure:", "failed to parse the pdf file:")):
            return parse_failure_guidance(mime_type)
    return ""


def document_parse_failure(document):
    if not isinstance(document, dict) or not isinstance(document.get("indexStatus"), dict):
        return ""
    content = document.get("content")
    mime_type = content.get("mimeType") if isinstance(content, dict) else None
    return import_parse_failure(document["indexStatus"].get("errorSamples"), mime_type)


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
