"""GitHub App installation binding (W1 security).

Attack: GET /api/github/setup?installation_id=<victim's id> used to attach ANY
installation to the caller's tenant (installation_id is attacker-chosen query
data). These tests pin the fix:

  * binding needs a session + the signed, single-use, short-lived state minted
    by /api/github/install for the SAME tenant+user;
  * an installation already bound to another tenant -> 409 (super-admin may
    move it);
  * ownership proof: user-to-server /user/installations when GitHub sends an
    OAuth code, else the installation must be freshly created;
  * /api/github/webhook signature handling (+ unsigned legacy mode never
    unbinds without GitHub confirming);
  * /api/github/disconnect is POST/DELETE only and tenant-scoped.

No DB, no network: sessions, tenant storage and every GitHub call are faked.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import time
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api import github_app as ga
from api import github_oauth as go
from security import github_install_state as gis

VICTIM_INSTALL = 1001
ATTACKER_INSTALL = 2002
SESSIONS = {
    "sess-a": {"tenant_id": "tenant-a", "user_id": "user-a", "email": "a@victim.test"},
    "sess-b": {"tenant_id": "tenant-b", "user_id": "user-b", "email": "b@attacker.test"},
    "sess-b2": {"tenant_id": "tenant-b", "user_id": "user-b2", "email": "b2@attacker.test"},
    "sess-super": {"tenant_id": "tenant-ops", "user_id": "user-ops", "email": "ops@squadcode.test"},
}


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


@pytest.fixture
def env(monkeypatch):
    """Fake sessions, tenant store and GitHub. Yields a namespace."""
    tenants = {
        "tenant-a": {"id": "tenant-a", "github_app": [{
            "installation_id": VICTIM_INSTALL, "account_login": "victim-org",
            "account_type": "Organization", "installed_at": "2026-01-01T00:00:00+00:00",
        }], "github_token": None},
        "tenant-b": {"id": "tenant-b", "github_app": None, "github_token": "pat-b",
                     "github_connected": True},
        "tenant-ops": {"id": "tenant-ops"},
    }
    github = {
        VICTIM_INSTALL: {"id": VICTIM_INSTALL, "created_at": "2026-01-01T00:00:00Z",
                         "account": {"login": "victim-org", "type": "Organization"}},
        ATTACKER_INSTALL: {"id": ATTACKER_INSTALL, "created_at": _iso(time.time() + 5),
                           "account": {"login": "attacker", "type": "User"}},
    }
    calls = {"fetch": [], "user_check": []}

    import api.auth as auth_mod
    import identity.resolver as resolver

    monkeypatch.setattr(auth_mod, "get_session", lambda tok: dict(SESSIONS[tok]) if tok in SESSIONS else None)
    monkeypatch.setattr(resolver, "load_json", lambda name: json.loads(json.dumps(tenants)) if name == "tenants" else {})

    def _save(name, data):
        assert name == "tenants"
        tenants.clear()
        tenants.update(json.loads(json.dumps(data)))
    monkeypatch.setattr(resolver, "save_json", _save)

    async def _fetch(installation_id):
        calls["fetch"].append(int(installation_id))
        inst = github.get(int(installation_id))
        if inst is None:
            raise ga.GitHubAPIError(404, "Not Found")
        return dict(inst)
    monkeypatch.setattr(ga, "_fetch_installation", _fetch)

    user_access = {"ok": set()}

    async def _user_check(code, installation_id):
        calls["user_check"].append((code, int(installation_id)))
        return (int(installation_id) in user_access["ok"], "fake")
    monkeypatch.setattr(ga, "_user_can_access_installation", _user_check)

    monkeypatch.setenv("ADMIN_JWT_SECRET", "test-admin-jwt-secret")
    monkeypatch.delenv("SQ_GITHUB_INSTALL_STATE_SECRET", raising=False)
    monkeypatch.setenv("SQ_SUPER_ADMIN_EMAILS", "ops@squadcode.test")
    monkeypatch.delenv("ADMIN_WEB_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_APP_WEBHOOK_SECRET", raising=False)
    monkeypatch.setattr(ga, "GITHUB_APP_WEBHOOK_SECRET", "")
    monkeypatch.setattr(ga, "GITHUB_APP_NAME", "acme-squad")  # no default: each install names its App
    monkeypatch.setattr(gis, "_redis", lambda: None)
    gis._local_used.clear()
    ga._token_cache.clear()

    app = FastAPI()
    app.include_router(go.router)   # same order as main.py
    app.include_router(ga.router)
    client = TestClient(app, follow_redirects=False)

    class NS:
        pass
    ns = NS()
    ns.client, ns.tenants, ns.github, ns.calls, ns.user_access = client, tenants, github, calls, user_access
    yield ns
    gis._local_used.clear()


def _ids(tenants, tid):
    return [int(i["installation_id"]) for i in (tenants.get(tid, {}).get("github_app") or [])]


def _start_install(ns, session="sess-b", redirect=None):
    """Hit /api/github/install like the portal's Connect button; return state."""
    params = {"redirect": redirect} if redirect else {}
    r = ns.client.get("/api/github/install", params=params, cookies={"session": session})
    assert r.status_code in (302, 307), r.text
    loc = urlparse(r.headers["location"])
    assert loc.netloc == "github.com" and loc.path.endswith("/installations/new")
    return parse_qs(loc.query)["state"][0]


def _setup(ns, session="sess-b", **params):
    cookies = {"session": session} if session else {}
    return ns.client.get("/api/github/setup", params=params, cookies=cookies)


# ── install ───────────────────────────────────────────────────────────────

def test_install_requires_login(env):
    assert env.client.get("/api/github/install").status_code == 401


def test_install_state_is_signed_and_bound_to_caller(env):
    state = _start_install(env)
    payload = gis.verify_state(state, "tenant-b", "user-b")
    assert payload["exp"] - payload["iat"] == gis.STATE_TTL_SECONDS
    with pytest.raises(gis.InstallStateError):
        gis.verify_state(state, "tenant-a", "user-a")


@pytest.mark.parametrize("redirect", ["//evil.example/x", "https://evil.example", "/\\evil.example"])
def test_install_redirect_cannot_leave_the_portal(env, redirect):
    state = _start_install(env, redirect=redirect)
    assert gis.peek_state(state)["r"] == "/setup"   # squad-core: the Admin UI's Setup page


def test_install_503_without_any_signing_secret(env, monkeypatch):
    for name in gis._SECRET_ENV_ORDER:
        monkeypatch.delenv(name, raising=False)
    import identity.github_app_key as key_mod
    monkeypatch.setattr(key_mod, "get_github_app_private_key", lambda: "")
    r = env.client.get("/api/github/install", cookies={"session": "sess-b"})
    assert r.status_code == 503


# ── the hijack ────────────────────────────────────────────────────────────

def test_attacker_without_state_cannot_attach_victim_installation(env):
    r = _setup(env, installation_id=VICTIM_INSTALL, setup_action="install")
    assert r.status_code == 400
    assert "missing_state" in r.text
    assert VICTIM_INSTALL not in _ids(env.tenants, "tenant-b")
    assert _ids(env.tenants, "tenant-a") == [VICTIM_INSTALL]


def test_attacker_with_own_valid_state_gets_409_for_bound_installation(env):
    state = _start_install(env)
    r = _setup(env, installation_id=VICTIM_INSTALL, setup_action="install", state=state)
    assert r.status_code == 409
    assert "installation_already_linked" in r.text
    assert _ids(env.tenants, "tenant-a") == [VICTIM_INSTALL]
    assert _ids(env.tenants, "tenant-b") == []


def test_attacker_cannot_attach_unbound_preexisting_installation(env):
    """Victim installed the App long ago but it is not bound anywhere: a valid
    attacker state is still not ownership -> 403 (created_at predates state)."""
    env.tenants["tenant-a"]["github_app"] = None
    state = _start_install(env)
    r = _setup(env, installation_id=VICTIM_INSTALL, setup_action="install", state=state)
    assert r.status_code == 403
    assert "ownership_unverified" in r.text
    assert _ids(env.tenants, "tenant-b") == []


@pytest.mark.parametrize("bad_state", ["garbage", "abc.def", "e30.AAAA"])
def test_forged_state_is_403(env, bad_state):
    r = _setup(env, installation_id=ATTACKER_INSTALL, setup_action="install", state=bad_state)
    assert r.status_code == 403
    assert _ids(env.tenants, "tenant-b") == []


def test_tampered_state_tenant_is_403(env):
    state = _start_install(env)
    body, _, sig = state.partition(".")
    payload = json.loads(gis._b64d(body))
    payload["t"] = "tenant-a"
    forged = gis._b64e(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()) + "." + sig
    r = _setup(env, session="sess-a", installation_id=ATTACKER_INSTALL, state=forged)
    assert r.status_code == 403


def test_state_of_another_tenant_or_user_is_403(env):
    victim_state = _start_install(env, session="sess-a")
    r = _setup(env, session="sess-b", installation_id=ATTACKER_INSTALL, state=victim_state)
    assert r.status_code == 403 and "state_mismatch" in r.text
    other_user_state = _start_install(env, session="sess-b2")
    r = _setup(env, session="sess-b", installation_id=ATTACKER_INSTALL, state=other_user_state)
    assert r.status_code == 403 and "state_mismatch" in r.text
    assert _ids(env.tenants, "tenant-b") == []


def test_expired_state_is_400(env):
    old = gis.mint_state("tenant-b", "user-b", now=time.time() - gis.STATE_TTL_SECONDS - 5)
    r = _setup(env, installation_id=ATTACKER_INSTALL, setup_action="install", state=old)
    assert r.status_code == 400 and "expired_state" in r.text
    assert _ids(env.tenants, "tenant-b") == []


def test_reused_state_is_400(env):
    state = _start_install(env)
    assert _setup(env, installation_id=ATTACKER_INSTALL, setup_action="install", state=state).status_code == 307
    env.tenants["tenant-b"]["github_app"] = None  # binding removed; replay must still fail
    r = _setup(env, installation_id=ATTACKER_INSTALL, setup_action="install", state=state)
    assert r.status_code == 400 and "state_reused" in r.text
    assert _ids(env.tenants, "tenant-b") == []


def test_setup_without_session_is_401(env):
    state = _start_install(env)
    r = _setup(env, session=None, installation_id=ATTACKER_INSTALL, state=state)
    assert r.status_code == 401
    assert _ids(env.tenants, "tenant-b") == []


def test_unknown_installation_is_400(env):
    state = _start_install(env)
    r = _setup(env, installation_id=999999, setup_action="install", state=state)
    assert r.status_code == 400 and "installation_not_found" in r.text


# ── happy paths ───────────────────────────────────────────────────────────

def test_happy_path_fresh_install_binds(env):
    state = _start_install(env, redirect="/onboarding")
    r = _setup(env, installation_id=ATTACKER_INSTALL, setup_action="install", state=state)
    assert r.status_code == 307
    # squad-core: lands on the Admin UI's Setup page (absolute; the hosted /onboarding does not exist)
    assert r.headers["location"].startswith("http://127.0.0.1:3002/setup?github_connected=attacker") \
        or "/setup?github_connected=attacker" in r.headers["location"]
    assert _ids(env.tenants, "tenant-b") == [ATTACKER_INSTALL]
    assert env.tenants["tenant-b"]["github_app"][0]["account_type"] == "User"


def test_happy_path_user_to_server_verification_with_code(env):
    """OAuth-on-install: a pre-existing installation is accepted when the
    authorising GitHub user can see it via GET /user/installations."""
    env.github[3003] = {"id": 3003, "created_at": "2025-01-01T00:00:00Z",
                        "account": {"login": "b-org", "type": "Organization"}}
    env.user_access["ok"].add(3003)
    state = _start_install(env)
    r = _setup(env, installation_id=3003, setup_action="install", state=state, code="oauth-code")
    assert r.status_code == 307
    assert _ids(env.tenants, "tenant-b") == [3003]
    assert env.calls["user_check"] == [("oauth-code", 3003)]


def test_code_for_inaccessible_installation_is_403(env):
    env.tenants["tenant-a"]["github_app"] = None
    state = _start_install(env)
    r = _setup(env, installation_id=VICTIM_INSTALL, setup_action="install", state=state, code="attacker-code")
    assert r.status_code == 403 and "installation_not_accessible" in r.text
    assert _ids(env.tenants, "tenant-b") == []


def test_oauth_callback_with_installation_delegates_to_binding(env):
    """With OAuth-on-install GitHub redirects to /api/github/callback (served
    by api.github_oauth) — it must run the same binding checks."""
    env.github[3003] = {"id": 3003, "created_at": "2025-01-01T00:00:00Z",
                        "account": {"login": "b-org", "type": "Organization"}}
    env.user_access["ok"].add(3003)
    r = env.client.get("/api/github/callback", params={
        "code": "c", "installation_id": 3003, "setup_action": "install",
    }, cookies={"session": "sess-b"})
    assert r.status_code == 400  # no state
    state = _start_install(env)
    r = env.client.get("/api/github/callback", params={
        "code": "c", "installation_id": 3003, "setup_action": "install", "state": state,
    }, cookies={"session": "sess-b"})
    assert r.status_code == 307
    assert _ids(env.tenants, "tenant-b") == [3003]


def test_already_bound_to_same_tenant_is_noop_success(env):
    """GitHub's 'configure' page redirects with setup_action=update and no
    state; that must not error for the owning tenant (and changes nothing)."""
    before = json.dumps(env.tenants, sort_keys=True)
    r = _setup(env, session="sess-a", installation_id=VICTIM_INSTALL, setup_action="update")
    assert r.status_code == 307
    assert "github_connected=victim-org" in r.headers["location"]
    assert json.dumps(env.tenants, sort_keys=True) == before
    assert env.calls["fetch"] == []


def test_pending_org_approval_redirects_without_binding(env):
    r = _setup(env, setup_action="request")
    assert r.status_code == 307 and "github_error=pending_approval" in r.headers["location"]


def test_super_admin_may_move_installation(env):
    env.github[VICTIM_INSTALL]["created_at"] = _iso(time.time() + 5)
    state = _start_install(env, session="sess-super")
    r = _setup(env, session="sess-super", installation_id=VICTIM_INSTALL, setup_action="install", state=state)
    assert r.status_code == 307
    assert _ids(env.tenants, "tenant-ops") == [VICTIM_INSTALL]
    assert _ids(env.tenants, "tenant-a") == []


# ── real user-to-server helper against a mocked GitHub ───────────────────

def test_user_can_access_installation_uses_user_installations(monkeypatch):
    seen = []

    def handler(request: httpx.Request):
        seen.append((request.method, request.url.path, request.headers.get("authorization")))
        if request.url.path == "/login/oauth/access_token":
            return httpx.Response(200, json={"access_token": "ghu_user"})
        if request.url.path == "/user/installations":
            return httpx.Response(200, json={"installations": [{"id": 7}, {"id": 8}]})
        return httpx.Response(404)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(ga.httpx, "AsyncClient",
                        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setattr(ga, "GITHUB_APP_CLIENT_ID", "cid")
    monkeypatch.setattr(ga, "GITHUB_APP_CLIENT_SECRET", "csecret")
    import asyncio
    assert asyncio.run(ga._user_can_access_installation("code", 8)) == (True, "ok")
    assert asyncio.run(ga._user_can_access_installation("code", 9))[0] is False
    assert ("GET", "/user/installations", "Bearer ghu_user") in seen

    monkeypatch.setattr(ga, "GITHUB_APP_CLIENT_SECRET", "")
    assert asyncio.run(ga._user_can_access_installation("code", 8)) == (False, "oauth_not_configured")


def test_nonce_store_uses_redis_set_nx(monkeypatch):
    calls = []

    class FakeRedis:
        def __init__(self):
            self.keys = set()

        def set(self, key, value, nx=False, ex=None):
            calls.append((key, nx, ex))
            if key in self.keys:
                return None
            self.keys.add(key)
            return True

    fake = FakeRedis()
    monkeypatch.setattr(gis, "_redis", lambda: fake)
    assert gis.consume_nonce("n1") is True
    assert gis.consume_nonce("n1") is False
    assert calls[0][1] is True and calls[0][2] > gis.STATE_TTL_SECONDS


# ── webhook ───────────────────────────────────────────────────────────────

def _deleted_payload(installation_id=VICTIM_INSTALL):
    return json.dumps({"action": "deleted", "installation": {"id": installation_id}}).encode()


def _post_webhook(ns, body, sig=None, event="installation"):
    headers = {"X-GitHub-Event": event, "Content-Type": "application/json"}
    if sig is not None:
        headers["X-Hub-Signature-256"] = sig
    return ns.client.post("/api/github/webhook", content=body, headers=headers)


def _sign(secret, body):
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def test_webhook_valid_signature_processes_event(env, monkeypatch):
    monkeypatch.setenv("GITHUB_APP_WEBHOOK_SECRET", "whsec")
    body = _deleted_payload()
    r = _post_webhook(env, body, _sign("whsec", body))
    assert r.status_code == 200
    assert _ids(env.tenants, "tenant-a") == []
    assert env.calls["fetch"] == []  # signed: trusted, no extra lookup


@pytest.mark.parametrize("sig", [None, "", "sha256=deadbeef", "sha1=abc"])
def test_webhook_bad_or_missing_signature_is_401(env, monkeypatch, sig):
    monkeypatch.setenv("GITHUB_APP_WEBHOOK_SECRET", "whsec")
    r = _post_webhook(env, _deleted_payload(), sig)
    assert r.status_code == 401
    assert _ids(env.tenants, "tenant-a") == [VICTIM_INSTALL]


def test_webhook_signed_with_wrong_secret_is_401(env, monkeypatch):
    monkeypatch.setenv("GITHUB_APP_WEBHOOK_SECRET", "whsec")
    body = _deleted_payload()
    assert _post_webhook(env, body, _sign("other", body)).status_code == 401


def test_webhook_unset_secret_fail_closed_flag_is_503(env, monkeypatch):
    r = _post_webhook(env, _deleted_payload())
    assert r.status_code == 503
    assert _ids(env.tenants, "tenant-a") == [VICTIM_INSTALL]


def test_webhook_unset_secret_fails_closed_by_default(env):
    """No secret and no flag -> 503 (fail-closed is the default since W1)."""
    r = _post_webhook(env, _deleted_payload())
    assert r.status_code == 503
    assert _ids(env.tenants, "tenant-a") == [VICTIM_INSTALL]


def test_webhook_invalid_json_is_400(env, monkeypatch):
    monkeypatch.setenv("GITHUB_APP_WEBHOOK_SECRET", "whsec")
    assert _post_webhook(env, b"not json", _sign("whsec", b"not json")).status_code == 400


# ── disconnect ────────────────────────────────────────────────────────────

def test_disconnect_get_is_405(env):
    r = env.client.get("/api/github/disconnect", cookies={"session": "sess-a"})
    assert r.status_code == 405
    assert _ids(env.tenants, "tenant-a") == [VICTIM_INSTALL]


def test_disconnect_requires_login(env):
    assert env.client.post("/api/github/disconnect").status_code == 401


def test_disconnect_cross_tenant_is_404(env):
    r = env.client.post("/api/github/disconnect", params={"installation_id": VICTIM_INSTALL},
                        cookies={"session": "sess-b"})
    assert r.status_code == 404
    assert _ids(env.tenants, "tenant-a") == [VICTIM_INSTALL]


@pytest.mark.parametrize("method", ["post", "delete"])
def test_disconnect_own_installation(env, method):
    ga._token_cache[VICTIM_INSTALL] = ("tok", time.time() + 3600)
    r = getattr(env.client, method)("/api/github/disconnect", params={"installation_id": VICTIM_INSTALL},
                                    cookies={"session": "sess-a"})
    assert r.status_code == 200
    assert _ids(env.tenants, "tenant-a") == []
    assert VICTIM_INSTALL not in ga._token_cache


def test_disconnect_all_clears_app_and_pat(env):
    r = env.client.post("/api/github/disconnect", cookies={"session": "sess-b"})
    assert r.status_code == 200
    t = env.tenants["tenant-b"]
    # Explicit None (not popped) so db.update_tenant actually clears columns.
    assert "github_token" in t and t["github_token"] is None
    assert t["github_app"] is None and t["github_connected"] is False
    assert _ids(env.tenants, "tenant-a") == [VICTIM_INSTALL]
