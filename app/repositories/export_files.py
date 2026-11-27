"""Immutable private CSV objects. Only the owner-checked Monitor download route reads them."""
from __future__ import annotations

import re
from functools import cached_property
from urllib.parse import quote
from uuid import uuid4

import google.auth
from google.auth.transport.requests import AuthorizedSession
import requests


class ExportStorageUnavailable(RuntimeError):
    pass


class ExportFiles:
    def __init__(self, bucket: str, *, session=None, endpoint="https://storage.googleapis.com"):
        self.bucket = bucket
        self._session = session
        self.endpoint = endpoint

    @cached_property
    def http(self):
        if self._session is not None:
            return self._session
        credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        return AuthorizedSession(credentials)

    def write(self, job_id: str, data: bytes) -> dict:
        if not self.bucket:
            raise ExportStorageUnavailable("CSVの保存先が設定されていません。")
        if not re.fullmatch(r"export_[0-9a-f]{40}", job_id):
            raise ValueError("Invalid export job ID")
        name = f"exports/v1/{job_id}/{uuid4().hex}.csv"
        with self.http.post(
            f"{self.endpoint}/upload/storage/v1/b/{self.bucket}/o",
            params={"uploadType": "media", "name": name, "ifGenerationMatch": "0", "fields": "generation,size"},
            headers={"Content-Type": "text/csv; charset=utf-8"},
            data=data, timeout=(5, 120),
        ) as response:
            response.raise_for_status()
            meta = response.json()
        if not str(meta.get("generation", "")).isdigit() or str(meta.get("size")) != str(len(data)):
            raise ExportStorageUnavailable("CSVの保存結果を確認できません。")
        return {"bucket": self.bucket, "name": name, "generation": str(meta["generation"]), "size": len(data)}

    def _url(self, ref: dict) -> str:
        if (not self.bucket or ref.get("bucket") != self.bucket
                or not re.fullmatch(r"exports/v1/export_[0-9a-f]{40}/[0-9a-f]{32}\.csv", str(ref.get("name", "")))
                or not str(ref.get("generation", "")).isdigit()):
            raise ExportStorageUnavailable("CSVの保存情報を確認できません。")
        return f"{self.endpoint}/storage/v1/b/{self.bucket}/o/{quote(ref['name'], safe='')}"

    def open(self, ref: dict):
        response = self.http.get(self._url(ref), params={"alt": "media", "generation": ref["generation"]},
                                 stream=True, timeout=(5, 60))
        try:
            response.raise_for_status()
        except requests.RequestException:
            response.close()
            raise
        return response

    def delete(self, ref: dict) -> None:
        with self.http.delete(self._url(ref), params={"generation": ref["generation"],
                                                       "ifGenerationMatch": ref["generation"]},
                              timeout=(5, 30)) as response:
            if response.status_code != 404:
                response.raise_for_status()
