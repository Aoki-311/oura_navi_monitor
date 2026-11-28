"""Loopback GCS media endpoint for real export-job and browser checks (no Google credentials)."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import tempfile
import threading
import time
from urllib.parse import parse_qs, unquote, urlsplit

import requests

from app.repositories.export_files import ExportFiles


def local_export_files(*, download_chunk_delay=0):
    temporary = tempfile.TemporaryDirectory(prefix="monitor-export-objects-")
    bucket = "monitor-export-browser"
    pattern = re.compile(r"exports/v1/export_[0-9a-f]{40}/([0-9a-f]{32})\.csv")

    class ObjectService(BaseHTTPRequestHandler):
        def reply(self, code, content=b"", mime="application/json"):
            self.send_response(code)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            if mime.startswith("text/csv") and download_chunk_delay:
                try:
                    for offset in range(0, len(content), 32768):
                        self.wfile.write(content[offset:offset + 32768])
                        self.wfile.flush()
                        time.sleep(download_chunk_delay)
                except (BrokenPipeError, ConnectionResetError):
                    pass  # The browser cancellation deliberately closes the media connection.
            else:
                self.wfile.write(content)

        def object_path(self, name):
            match = pattern.fullmatch(name)
            if match:
                return Path(temporary.name) / (match.group(1) + ".csv")

        def do_POST(self):
            url = urlsplit(self.path)
            q = parse_qs(url.query)
            path = self.object_path(q.get("name", [""])[0])
            if url.path != f"/upload/storage/v1/b/{bucket}/o" or path is None or q.get("ifGenerationMatch") != ["0"]:
                return self.reply(400)
            payload = self.rfile.read(int(self.headers["content-length"]))
            try:
                with path.open("xb") as out:
                    out.write(payload)
            except FileExistsError:
                return self.reply(412)
            self.reply(200, json.dumps({"generation": "1", "size": str(len(payload))}).encode())

        def lookup(self):
            url = urlsplit(self.path)
            prefix = f"/storage/v1/b/{bucket}/o/"
            if not url.path.startswith(prefix) or parse_qs(url.query).get("generation") != ["1"]:
                return None
            return self.object_path(unquote(url.path[len(prefix):]))

        def do_GET(self):
            path = self.lookup()
            if path is None or not path.is_file():
                return self.reply(404)
            self.reply(200, path.read_bytes(), "text/csv; charset=utf-8")

        def do_DELETE(self):
            path = self.lookup()
            if path is None or not path.exists():
                return self.reply(404)
            if parse_qs(urlsplit(self.path).query).get("ifGenerationMatch") != ["1"]:
                return self.reply(412)
            path.unlink()
            self.reply(204)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), ObjectService)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return ExportFiles(bucket, session=requests.Session(), endpoint=f"http://127.0.0.1:{server.server_port}")


def seed_export_roster(seed, collection, client, count=4400):
    batch = client.batch()
    for index in range(count):
        rid = f"roster_{index:020x}"
        batch.set(collection.document(rid), {
            **seed, "roster_id": rid, "name": "利用者" + str(index),
            "email": f"{rid}@example.invalid", "user_id": "", "chat_user_id": "",
        })
        if (index + 1) % 250 == 0:
            batch.commit()
            batch = client.batch()
    if count % 250:
        batch.commit()
