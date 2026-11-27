import time

from app.security.auth import iap_keys
from e2e.local_iap import AUDIENCE, LocalIapKeys
from fastapi.testclient import TestClient

from app.main import app
from app.settings import get_settings


def _settings(**updates):
    return get_settings().model_copy(update=updates)


def test_signed_iap_is_required_and_allowlisted() -> None:
    keys = LocalIapKeys()
    app.dependency_overrides[iap_keys] = lambda: keys
    app.dependency_overrides[get_settings] = lambda: _settings(
        monitor_admin_allowlist="admin@example.com", monitor_iap_audience=AUDIENCE,
        monitor_allow_unverified_local=False,
    )
    client = TestClient(app)
    try:
        for path in ("/dashboard", "/dashboard/materials", "/api/analytics/overview", "/api/admin/users",
                     "/api/admin/rag-versions", "/api/export/jobs/test/download"):
            assert client.get(path, headers={"x-goog-authenticated-user-email": "admin@example.com"}).status_code == 401
        assert client.get("/dashboard", headers={"x-monitor-admin-email": "admin@example.com"}).status_code == 401
        for changes in ({"aud": "/other"}, {"iss": "other"}, {"exp": int(time.time()) - 100}, {"sub": ""}):
            assertion = keys.assertion("admin@example.com", **changes)
            assert client.get("/dashboard", headers={"x-goog-iap-jwt-assertion": assertion}).status_code == 401
        other = keys.assertion("other@example.com")
        assert client.get("/dashboard", headers={"x-goog-iap-jwt-assertion": other,
                          "x-goog-authenticated-user-email": "admin@example.com"}).status_code == 403
        invalid = LocalIapKeys().assertion("admin@example.com")
        assert client.get("/dashboard", headers={"x-goog-iap-jwt-assertion": invalid}).status_code == 401
        dashboard = client.get("/dashboard", headers={"x-goog-iap-jwt-assertion": keys.assertion("ADMIN@example.com")})
        assert dashboard.status_code == 200
        assert dashboard.headers["cache-control"] == "no-cache, no-store, must-revalidate"
        asset = client.get("/dashboard-assets/app.js")
        assert asset.status_code == 200
        assert asset.headers["cache-control"] == "private, no-cache"
        cached = client.get("/dashboard-assets/app.js", headers={"If-None-Match": asset.headers["etag"]})
        assert cached.status_code == 304
        assert cached.content == b""
    finally:
        app.dependency_overrides.clear()


def test_empty_admin_allowlist_fails_closed() -> None:
    app.dependency_overrides[get_settings] = lambda: _settings(
        monitor_admin_allowlist="",
    )
    client = TestClient(app)
    try:
        response = client.get(
            "/dashboard",
            headers={
                "x-goog-authenticated-user-email": (
                    "accounts.google.com:admin@example.com"
                )
            },
        )
        assert response.status_code == 500
    finally:
        app.dependency_overrides.clear()


def test_local_admin_header_requires_explicit_local_mode(monkeypatch) -> None:
    client = TestClient(app)
    try:
        app.dependency_overrides[get_settings] = lambda: _settings(
            monitor_admin_allowlist="admin@example.com",
            monitor_allow_unverified_local=False,
        )
        assert client.get(
            "/dashboard",
            headers={"x-monitor-admin-email": "admin@example.com"},
        ).status_code == 401

        app.dependency_overrides[get_settings] = lambda: _settings(
            monitor_admin_allowlist="admin@example.com",
            monitor_allow_unverified_local=True,
        )
        assert client.get(
            "/dashboard",
            headers={"x-monitor-admin-email": "admin@example.com"},
        ).status_code == 200
        monkeypatch.setenv("K_SERVICE", "monitor")
        assert client.get(
            "/dashboard",
            headers={"x-monitor-admin-email": "admin@example.com"},
        ).status_code == 401
    finally:
        app.dependency_overrides.clear()
