"""Validate a production release/acceptance handoff; publishing is explicit.

Input comes from the production release operator, never from the Monitor UI.
The worker independently reads live Cloud Run traffic before using this receipt.
"""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re

from google.cloud import firestore
from google.oauth2 import service_account

from app.domain.rag_versions import LIBRARIES, VersionConflict


def validate(raw, catalog):
    proof = {key: raw.get(key) for key in ("service", "revision", "library", "planDigest", "validUntil")}
    lib = LIBRARIES.get(proof["library"])
    if (proof["service"] != "lcs-rag-app" or not lib or not re.fullmatch(r"lcs-rag-app-[a-z0-9-]+", str(proof["revision"]))
            or not re.fullmatch(r"[a-f0-9]{64}", str(proof["planDigest"]))):
        raise VersionConflict("本番リリース・ライブラリ・換版の組み合わせを確認してください")
    expiry = datetime.fromisoformat(str(proof["validUntil"]).replace("Z", "+00:00"))
    if not expiry.tzinfo or expiry <= datetime.now(timezone.utc):
        raise VersionConflict("照合記録の有効期限が切れています")
    proof["validUntil"] = expiry
    release_rows = {}
    for line in catalog.splitlines():
        if line.strip():
            row = json.loads(line)
            doc_id = row.get("id")
            if not isinstance(doc_id, str) or doc_id in release_rows:
                raise VersionConflict("本番資料目録の文書 ID が不正または重複しています")
            release_rows[doc_id] = row
    for which in ("old", "new"):
        expected = raw[which]
        row = lib.validate_document(release_rows.get(expected["id"]), expected["id"])
        if row != expected:
            raise VersionConflict("本番問答が許可した目録と換版 manifest が一致しません")
        key = which + "Citation"
        if key in raw:
            entry = raw[key]
            if (entry.get("revision") != proof["revision"] or entry.get("documentId") != row["id"]
                    or entry.get("url") != row["structData"]["url"] or not str(entry.get("requestId") or "").strip()
                    or not re.fullmatch(r"[0-9a-f]{32}", str(entry.get("runId")))):
                raise VersionConflict("本番引用の照合情報が不正です")
            proof[key] = {k: entry[k] for k in ("revision", "documentId", "url", "requestId", "runId")}
    if raw["old"]["id"] == raw["new"]["id"]:
        raise VersionConflict("旧版と新版には異なる文書 ID が必要です")
    return {**proof, "readerCompatible": True}


def publish(proof, raw, credential_file=None):
    options = {}
    if credential_file:
        options["credentials"] = service_account.Credentials.from_service_account_file(str(credential_file))
    elif not (os.environ.get("K_SERVICE") or os.environ.get("CLOUD_RUN_JOB") or os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")):
        raise VersionConflict("ローカル実行ではこの操作用の認証情報を指定してください")
    db = firestore.Client(project="lcs-developer-483404", database="lcs-user-data", **options)
    ref = db.collection("monitor_rag_replacements").document(proof["library"])
    output = db.collection("rag_reader_releases").document(proof["planDigest"])

    @firestore.transactional
    def save(tx):
        job = (ref.get(transaction=tx).to_dict() or {}).get("job") or {}
        if (job.get("id") != proof["planDigest"] or
                any(job.get(which, {}).get("row") != raw[which] for which in ("old", "new")) or
                any(proof[key]["runId"] != job.get("runId") for key in ("oldCitation","newCitation") if key in proof)):
            raise VersionConflict("登録中の換版と根拠が一致しません")
        tx.set(output, proof)
    save(db.transaction())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--receipt", required=True, type=Path, help="production release/answer evidence JSON")
    parser.add_argument("--reader-catalog", required=True, type=Path, help="JSONL catalog actually loaded by this release")
    parser.add_argument("--publish", action="store_true")
    parser.add_argument("--credential-file", type=Path, help="explicit local release identity when publishing")
    args = parser.parse_args()
    raw = json.loads(args.receipt.read_text(encoding="utf-8"))
    proof = validate(raw, args.reader_catalog.read_text(encoding="utf-8-sig"))
    if args.publish:
        publish(proof, raw, args.credential_file)
    print(json.dumps({"library": proof["library"], "planDigest": proof["planDigest"], "published": args.publish}))


if __name__ == "__main__":
    main()
