"""Serve the real Monitor roster and IAP worker on loopback, with an in-memory IAP policy."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from json import dumps
import os
from pathlib import Path
from threading import Lock
from time import monotonic, sleep

import uvicorn
from requests import Response

from app.dependencies import get_user_directory_repository, get_user_management_service
from app.repositories.iap_policy import ACCESSOR, POLICY_URL, LcsIapPolicy
from app.services.user_management import UserManagementService
from e2e.local_browser_server import local_app


class LocalPolicy:
    def __init__(self, ledger):
        self.ledger = ledger
        self.lock = Lock()
        self.policy = {"version": 3, "etag": "0", "bindings": [{"role": ACCESSOR, "members": [
            "group:unchanged@example.invalid", "user:existing@example.invalid"]}]}
        self.events = []
        self.save()

    def save(self):
        dest = self.ledger.with_suffix(".tmp")
        dest.write_text(dumps({"policy":self.policy, "events":self.events}, indent=2))
        dest.replace(self.ledger)

    def post(self, url, *, json: dict, **_):
        # Match the production adapter's exact URL. Never forward a request.
        with self.lock:
            status = 200
            if url == POLICY_URL + ":getIamPolicy":
                assert json == {"options": {"requestedPolicyVersion": 3}}
                self.events.append("read")
            elif url == POLICY_URL + ":setIamPolicy":
                policy = json["policy"]
                if policy["etag"] != self.policy["etag"]:
                    status = 409
                elif self.ledger.with_suffix(".deny").exists():
                    status = 403
                    self.events.append("denied")
                else:
                    self.policy = deepcopy(policy)
                    self.policy["etag"] = str(int(policy["etag"]) + 1)
                    self.events.append("write")
            else:
                raise AssertionError(url)
            self.save()
            response = Response()
            response.status_code = status
            response._content = dumps(self.policy).encode()
            return response


def main():
    ledger = Path(os.environ["MONITOR_IAP_FIXTURE_LEDGER"])
    app = local_app(presentation="fresh")
    directory = app.dependency_overrides[get_user_directory_repository]()
    policy = LcsIapPolicy(LocalPolicy(ledger))
    with ThreadPoolExecutor(max_workers=2) as executor:
        def drain():
            deadline = monotonic() + 90
            while ledger.with_suffix(".pause").exists():
                if monotonic() >= deadline:
                    raise TimeoutError("Local browser did not release the queue")
                sleep(.1)
            directory.iap_queue.drain(policy)

        def wake():
            executor.submit(drain)

        management = UserManagementService(directory=directory, iap_wake=wake)
        app.dependency_overrides[get_user_management_service] = lambda: management
        uvicorn.run(app, host="127.0.0.1", port=int(os.environ["MONITOR_LOCAL_PORT"]))


if __name__ == "__main__":
    main()
