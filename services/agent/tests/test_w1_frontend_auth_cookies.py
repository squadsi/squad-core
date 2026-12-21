"""test_w1_frontend_auth_cookies.py — W1 frontend security: cookie-only auth.

Audit (frontend.md S1/S2/S3/S6):
  * the Google OAuth callback redirected to the portal with the RAW session
    token in the URL (/?session=<token>) — session fixation + token leakage
    into nginx logs / browser history;
  * the admin token lived in localStorage; it must only ever travel in an
    HttpOnly cookie set by POST /auth/admin-login;
  * CSRF: the middleware let ANY request carrying a session/admin_token cookie
    through, i.e. cookie-authenticated mutations were unprotected.

These run against small FastAPI apps built from the real router / dependency /
middleware — no DB, no network (the Google token exchange is faked).
"""
from __future__ import annotations

from http.cookies import SimpleCookie
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

import api.auth as auth
from security.csrf import CSRFMiddleware

STATIC_TOKEN = "static-admin-token-for-tests"
RAW_SESSION = "raw-session-token-0123456789abcdef"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("ADMIN_WEB_TOKEN", STATIC_TOKEN)
    monkeypatch.setenv("ADMIN_JWT_SECRET", "jwt-secret-distinct-from-static")
    monkeypatch.setenv("CORS_ORIGINS", "http://localhost")
    # These exercise the legacy static-token break-glass path, i.e. the
    # ROLLBACK mode (default since 2026-11-09 is on = static refused; see
    # tests/test_retire_static_admin_token_2026_11_09.py).
    monkeypatch.setenv("SQ_DISABLE_STATIC_ADMIN_TOKEN", "off")
    monkeypatch.setattr(auth, "APP_URL", "http://localhost:8080")
    monkeypatch.setattr(auth, "PORTAL_URL", "")
    monkeypatch.setattr(auth, "ADMIN_URL", "")


def _set_cookies(resp) -> dict[str, SimpleCookie]:
    out: dict[str, SimpleCookie] = {}
    for raw in resp.headers.get_list("set-cookie"):
        c = SimpleCookie()
        c.load(raw)
        for name in c:
            out[name] = c
    return out


# ── Google OAuth callback: no token in the redirect URL ─────────────────────

class _FakeResp:
    def __init__(self, payload):
        self.status_code = 200
        self._payload = payload

    def json(self):
        return self._payload


class _FakeAsyncClient:
    def __init__(self, *a, **kw):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, **kw):
        return _FakeResp({"access_token": "google-access-token"})

    async def get(self, url, **kw):
        return _FakeResp({"email": "owner@example.com", "name": "Owner", "id": "g-123"})


@pytest.fixture
def oauth_client(monkeypatch):
    users = {"usr_1": {"id": "usr_1", "email": "owner@example.com", "google_id": "g-123",
                       "name": "Owner", "tenant_id": "tenant_1"}}
    tenants = {"tenant_1": {"id": "tenant_1", "status": "active", "owner_id": "usr_1"}}
    monkeypatch.setattr(auth, "GOOGLE_CLIENT_ID", "cid")
    monkeypatch.setattr(auth, "GOOGLE_CLIENT_SECRET", "csecret")
    monkeypatch.setattr(auth.httpx, "AsyncClient", _FakeAsyncClient)
    monkeypatch.setattr(auth, "load_json", lambda name: {"users": users, "tenants": tenants}.get(name, {}))
    monkeypatch.setattr(auth, "create_session", lambda *a, **kw: RAW_SESSION)
    app = FastAPI()
    app.include_router(auth.router)
    return TestClient(app, follow_redirects=False)


@pytest.mark.parametrize("dest", ["", "admin"])
@pytest.mark.parametrize("portal", ["https://squad.example.com", ""])
def test_oauth_callback_never_puts_session_token_in_redirect(oauth_client, monkeypatch, dest, portal):
    monkeypatch.setattr(auth, "PORTAL_URL", portal)
    if dest == "admin":
        monkeypatch.setattr(auth, "ADMIN_URL", "https://squad.example.com/ops")
    resp = oauth_client.get("/auth/google/callback", params={"code": "c", "state": f"spark:nonce::{dest}"})

    assert resp.status_code == 302
    location = resp.headers["location"]
    assert RAW_SESSION not in location
    query = parse_qs(urlsplit(location).query)
    assert not {"session", "token", "admin_token", "access_token"} & set(query)
    if dest == "admin":
        assert location == "https://squad.example.com/ops/"
    elif portal:
        assert location == f"{portal}/"

    # The session travels ONLY in the HttpOnly cookie on the redirect response.
    cookie = _set_cookies(resp)["session"]["session"]
    assert cookie.value == RAW_SESSION
    assert cookie["httponly"]
    assert cookie["samesite"].lower() == "lax"
    assert cookie["path"] == "/"


def test_oauth_session_cookie_is_secure_on_https_origin(oauth_client, monkeypatch):
    monkeypatch.setattr(auth, "PORTAL_URL", "https://squad.example.com")
    resp = oauth_client.get("/auth/google/callback", params={"code": "c", "state": "spark:n::"})
    assert _set_cookies(resp)["session"]["session"]["secure"]


# ── POST /auth/admin-login: HttpOnly cookie, nothing readable by JS ─────────

@pytest.fixture
def auth_client():
    app = FastAPI()
    app.include_router(auth.router)
    return TestClient(app)


def test_admin_login_sets_httponly_strict_cookie(auth_client):
    resp = auth_client.post("/auth/admin-login", json={"admin_token": STATIC_TOKEN})
    assert resp.status_code == 200

    morsel = _set_cookies(resp)["admin_token"]["admin_token"]
    assert morsel["httponly"]
    assert morsel["samesite"].lower() == "strict"
    assert morsel["path"] == "/"
    # The cookie holds a short-lived JWT, never the static god token…
    assert morsel.value and morsel.value != STATIC_TOKEN
    from security.admin_jwt import verify_admin_jwt
    assert verify_admin_jwt(morsel.value)["role"] == "admin"
    # …and neither the JWT nor the static token is in the JSON body.
    assert morsel.value not in resp.text
    assert STATIC_TOKEN not in resp.text


def test_admin_login_cookie_secure_on_https(auth_client, monkeypatch):
    monkeypatch.setattr(auth, "APP_URL", "https://squad.example.com")
    resp = auth_client.post("/auth/admin-login", json={"admin_token": STATIC_TOKEN})
    assert _set_cookies(resp)["admin_token"]["admin_token"]["secure"]


def test_admin_login_cookie_secure_behind_tls_terminating_proxy(auth_client):
    resp = auth_client.post("/auth/admin-login", json={"admin_token": STATIC_TOKEN},
                            headers={"X-Forwarded-Proto": "https"})
    assert _set_cookies(resp)["admin_token"]["admin_token"]["secure"]


def test_admin_login_rejects_bad_token_without_cookie(auth_client):
    resp = auth_client.post("/auth/admin-login", json={"admin_token": "nope"})
    assert resp.status_code == 401
    assert "admin_token" not in _set_cookies(resp)


def test_admin_logout_clears_cookie(auth_client):
    resp = auth_client.post("/auth/admin-logout")
    morsel = _set_cookies(resp)["admin_token"]["admin_token"]
    assert morsel.value == ""
    assert morsel["path"] == "/"


# ── Cookie auth on admin endpoints + CSRF for cookie-auth mutations ─────────

@pytest.fixture
def admin_app_client():
    from api.admin import verify_admin_token

    app = FastAPI()
    app.add_middleware(CSRFMiddleware)
    app.include_router(auth.router)

    @app.get("/api/admin/ping", dependencies=[Depends(verify_admin_token)])
    def _ping():
        return {"ok": True}

    @app.post("/api/admin/ping", dependencies=[Depends(verify_admin_token)])
    def _ping_post():
        return {"ok": True}

    return TestClient(app)


def _login(client: TestClient) -> None:
    # The SPA's login fetch is same-origin, so the browser sends Origin.
    resp = client.post("/auth/admin-login", json={"admin_token": STATIC_TOKEN},
                       headers={"Origin": "http://testserver"})
    assert resp.status_code == 200
    assert client.cookies.get("admin_token")


def test_admin_endpoint_requires_auth(admin_app_client):
    assert admin_app_client.get("/api/admin/ping").status_code == 401


def test_admin_cookie_authenticates_admin_endpoints(admin_app_client):
    _login(admin_app_client)
    assert admin_app_client.get("/api/admin/ping").json() == {"ok": True}
    # Same-origin mutation (browser sends Origin == Host) passes CSRF + auth.
    resp = admin_app_client.post("/api/admin/ping", headers={"Origin": "http://testserver"})
    assert resp.status_code == 200


def test_cookie_auth_mutation_from_foreign_origin_is_blocked(admin_app_client):
    _login(admin_app_client)
    resp = admin_app_client.post("/api/admin/ping", headers={"Origin": "https://evil.example"})
    assert resp.status_code == 403
    assert resp.json()["code"] == "CSRF_BLOCKED"
    # Sibling subdomain (same SITE → SameSite=Lax would still send the cookie).
    resp = admin_app_client.post("/api/admin/ping", headers={"Origin": "https://evil.example.com"})
    assert resp.status_code == 403


def test_cookie_auth_mutation_with_foreign_referer_is_blocked(admin_app_client):
    _login(admin_app_client)
    resp = admin_app_client.post("/api/admin/ping", headers={"Referer": "https://evil.example/x"})
    assert resp.status_code == 403


def test_cookie_alone_no_longer_bypasses_csrf(admin_app_client):
    _login(admin_app_client)
    resp = admin_app_client.post("/api/admin/ping")  # no Origin / Referer / marker
    assert resp.status_code == 403
    assert resp.json()["code"] == "CSRF_BLOCKED"


def test_frontend_csrf_marker_header_allows_originless_mutation(admin_app_client):
    _login(admin_app_client)
    resp = admin_app_client.post("/api/admin/ping", headers={"X-Requested-With": "squadcode-admin"})
    assert resp.status_code == 200


def test_allowlisted_origin_passes(admin_app_client):
    _login(admin_app_client)
    resp = admin_app_client.post("/api/admin/ping", headers={"Origin": "http://localhost"})
    assert resp.status_code == 200


def test_cli_static_header_flow_still_works(admin_app_client):
    """CLI / scripts: static ADMIN_WEB_TOKEN in x-admin-token, no cookie, no Origin."""
    client = admin_app_client
    assert client.get("/api/admin/ping", headers={"x-admin-token": STATIC_TOKEN}).status_code == 200
    assert client.post("/api/admin/ping", headers={"x-admin-token": STATIC_TOKEN}).status_code == 200
    assert client.post("/api/admin/ping", headers={"x-admin-token": "wrong"}).status_code == 401


def test_forged_admin_cookie_is_rejected(admin_app_client):
    admin_app_client.cookies.set("admin_token", "not-a-jwt")
    assert admin_app_client.get("/api/admin/ping").status_code == 401
