"""Compatibility contract shared by Monitor registration pages and workers."""


REGISTRATION_PROTOCOL_VERSION = 2


def require_supported_registration(record):
    # Receipts created before explicit versioning use the original protocol.
    version = record.get("registrationProtocol", 1) if isinstance(record, dict) else None
    if type(version) is not int or version not in (1, REGISTRATION_PROTOCOL_VERSION):
        from app.domain.rag_versions import VersionConflict
        raise VersionConflict("この受付の形式には対応していません。対応するバージョンの画面から元の受付を開いてください。")
