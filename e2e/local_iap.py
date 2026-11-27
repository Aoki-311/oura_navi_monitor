"""Disposable signing key for loopback fixtures. Never packaged in the service image."""
import json
import os
import time

import jwt
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import Request

from app.security.auth import IAP_ISSUER, iap_keys

AUDIENCE = "/projects/123/locations/local/services/monitor-fixture"


class LocalIapKeys(jwt.PyJWKClient):
    def __init__(self):
        super().__init__("https://fixture.invalid/keys")
        self.private = ec.generate_private_key(ec.SECP256R1())
        self.public = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(self.private.public_key()))
        self.public.update(kid="local", use="sig", alg="ES256")

    def fetch_data(self):
        return {"keys": [self.public]}

    def assertion(self, email, **changes):
        now = int(time.time())
        claims = {"iss": IAP_ISSUER, "sub": "fixture-subject", "aud": AUDIENCE, "email": email,
                  "iat": now, "exp": now + 300, **changes}
        return jwt.encode(claims, self.private, algorithm="ES256", headers={"kid": "local"})


def install_local_iap(app, settings, *, email="admin@example.invalid"):
    if os.environ.get("K_SERVICE") or not settings.monitor_allow_unverified_local:
        raise RuntimeError("This fixture requires explicit local mode")
    keys = LocalIapKeys()
    settings.monitor_iap_audience = AUDIENCE
    app.dependency_overrides[iap_keys] = lambda: keys

    @app.middleware("http")
    async def local_identity_proxy(request: Request, call_next):
        # A native download may travel on a fresh connection without the
        # browser driver's headers, but it retains the signed-in session cookie.
        identity = (email if request.cookies.get("demo_monitor_session") == "local-admin"
                    else request.headers.get("x-monitor-admin-email"))
        if identity and "x-goog-iap-jwt-assertion" not in request.headers:
            request.scope["headers"] = [*request.scope["headers"],
                                        (b"x-goog-iap-jwt-assertion", keys.assertion(identity).encode("ascii"))]
        return await call_next(request)
