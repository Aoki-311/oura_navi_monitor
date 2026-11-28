"""Synthetic Cloud Run readbacks for the loopback materials server."""
import json

import requests

from app.repositories.rag_worker import JOB, LOCATION, RUN, SERVICE, WORKER_ACCOUNT


def response(status, payload):
    result = requests.Response()
    result.status_code = status
    result._content = json.dumps(payload).encode()
    result._content_consumed = True
    return result


class LocalWorkerControl:
    revision = SERVICE + "-local"
    image = ("us-central1-docker.pkg.dev/lcs-developer-483404/cloud-run-source-deploy/"
             "oura-navi-monitor@sha256:" + "a" * 64)

    def __init__(self, state_file):
        self.state_file = state_file

    def get(self, url, **kwargs):
        state = self.state_file.read_text().strip()
        revision_name = f"{LOCATION}/services/{SERVICE}/revisions/{self.revision}"
        if url == RUN + revision_name:
            return response(200, {"name": revision_name, "containers": [{"image": self.image}]})
        assert url == RUN + JOB
        if state == "missing":
            return response(404, {})
        task = {
            "serviceAccount": "different" if state == "other-account" else WORKER_ACCOUNT,
            "containers": [{
                "image": self.image.replace("a" * 64, "b" * 64) if state == "other-image" else self.image,
                "command": ["python"],
                "args": ["-m", "app.jobs.refresh_analytics" if state == "other-entry" else "app.jobs.rag_versions"],
            }],
        }
        return response(200, {
            "name": JOB, "generation": "2", "observedGeneration": "1" if state in {"reconciling", "stale"} else "2",
            "reconciling": state == "reconciling",
            "terminalCondition": {"state": "CONDITION_FAILED" if state == "failed" else "CONDITION_SUCCEEDED"},
            "template": {"template": task},
        })

    def post(self, url, *, json, timeout):
        assert url == RUN + JOB + ":testIamPermissions" and json == {"permissions": ["run.jobs.run"]}
        return response(200, {"permissions": [] if self.state_file.read_text().strip() == "cannot-run" else ["run.jobs.run"]})
