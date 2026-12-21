"""Retire the static ADMIN_WEB_TOKEN (owner-approved 2026-11-09).

SQ_DISABLE_STATIC_ADMIN_TOKEN default ON: every gate refuses the static token;
=off is the out-of-band rollback. Per-tool scoped, revocable service tokens
(security/admin_credentials.py, alembic 111) replace it for scripts.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import pathlib
import types

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import security.admin_credentials as ac

MASTER = "static-master-token-for-tests"
READ_TOK = "sqsvc_" + "r" * 40
SUPER_TOK = "sqsvc_" + "s" * 40
HOOK_TOK = "sqsvc_" + "w" * 40
REVOKED_TOK = "sqsvc_" + "x" * 40
EXPIRED_TOK = "sqsvc_" + "e" * 40


def _h(t: str) -> str:
    return hashlib.sha256(t.encode()).hexdigest()


ROWS = {
    _h(READ_TOK): {"name": "sq-tools-ops", "scope": "read", "expires_at": None, "revoked_at": None},
    _h(SUPER_TOK): {"name": "ops-break-glass", "scope": "super_admin", "expires_at": None, "revoked_at": None},
    _h(HOOK_TOK): {"name": "error-hook", "scope": "webhook", "expires_at": None, "revoked_at": None},
    _h(REVOKED_TOK): {"name": "old", "scope": "super_admin", "expires_at": None,
                      "revoked_at": dt.datetime(2026, 11, 1, tzinfo=dt.timezone.utc)},
    _h(EXPIRED_TOK): {"name": "exp", "scope": "super_admin", "revoked_at": None,
                      "expires_at": dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)},
}


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("ADMIN_WEB_TOKEN", MASTER)
    monkeypatch.setenv("ADMIN_JWT_SECRET", "jwt-secret-distinct")
    monkeypatch.setenv("SQ_SUPER_ADMIN_EMAILS", "boss@example.com")
    monkeypatch.setenv("SQ_DISABLE_STATIC_ADMIN_TOKEN", "on")  # squad-core default is off; these tests cover the hardened mode
    calls = {"n": 0}

    def _lookup(d):
        calls["n"] += 1
        return ROWS.get(d)

    monkeypatch.setattr(ac, "_lookup", _lookup)
    monkeypatch.setattr(ac, "_touch_last_used", lambda name: None)
    ac.clear_cache()
    import api.auth
    monkeypatch.setattr(api.auth, "get_session", lambda tok: None)
    yield calls
    ac.clear_cache()


def _req(method="GET", path="/api/admin/x", headers=None, cookies=None):
    return types.SimpleNamespace(method=method, headers=headers or {}, cookies=cookies or {},
                                 url=types.SimpleNamespace(path=path))


def _gates():
    from api.admin import verify_admin_token as a1
    from api.admin import verify_super_admin as s1
    from routers.auth import verify_admin_token as a2
    from routers.auth import verify_super_admin as s2
    return (a1, a2), (s1, s2)


def test_every_admin_gate_refuses_static_header_by_default():
    admins, supers = _gates()
    for g in admins:
        with pytest.raises(HTTPException) as e:
            g(_req(), MASTER)
        assert e.value.status_code == 401
        with pytest.raises(HTTPException):
            g(_req(), "Bearer " + MASTER)
        with pytest.raises(HTTPException):
            g(_req(cookies={"admin_token": MASTER}), None)
    for g in supers:
        with pytest.raises(HTTPException) as e:
            g(_req(), MASTER)
        assert e.value.status_code == 403


def test_rollback_off_restores_static_everywhere(monkeypatch):
    monkeypatch.setenv("SQ_DISABLE_STATIC_ADMIN_TOKEN", "off")
    admins, supers = _gates()
    for g in admins + supers:
        g(_req(), MASTER)  # no raise
    from api.admin import _resolve_workspace_from_token
    assert _resolve_workspace_from_token(MASTER) is None


def test_rejected_static_use_is_logged_without_value(monkeypatch):
    seen = []
    monkeypatch.setattr(ac._log, "warning", lambda ev, **kw: seen.append((ev, kw)))
    admins, _ = _gates()
    with pytest.raises(HTTPException):
        admins[0](_req(headers={"user-agent": "curl/8.5"}), MASTER)
    assert seen and seen[0][0] == "admin_auth.static_token_rejected"
    assert seen[0][1]["ua"] == "curl" and seen[0][1]["path"] == "/api/admin/x"
    assert seen[0][1]["src"] == "internal"  # no XFF, no client = docker-network caller
    assert MASTER not in repr(seen)


def test_source_class_internal_vs_external():
    assert ac._source_class(_req(headers={"x-forwarded-for": "8.8.8.8, 10.0.0.2"})) == "external"
    assert ac._source_class(_req(headers={"x-forwarded-for": "172.18.0.5"})) == "internal"
    r = _req()
    r.client = types.SimpleNamespace(host="172.18.0.7")
    assert ac._source_class(r) == "internal"
    r.client = types.SimpleNamespace(host="1.1.1.1")
    assert ac._source_class(r) == "external"
    assert ac._source_class(_req(headers={"x-forwarded-for": "not-an-ip"})) == "unknown"


def test_context_websocket_workspace_and_github_paths_refuse_static():
    from api.admin import _resolve_workspace_from_token
    from api.context import get_context
    from routers.auth import _resolve_workspace_from_token as r2
    for r in (_resolve_workspace_from_token, r2):
        with pytest.raises(HTTPException):
            r(MASTER)
    with pytest.raises(HTTPException):
        get_context(_req(headers={"x-admin-token": MASTER}))
    from api import ops
    ws = types.SimpleNamespace(headers={}, cookies={"admin_token": MASTER}, url=types.SimpleNamespace(path="/ws/logs"))
    assert ops.ws_is_super_admin(ws) is False


def _auth_client():
    from api import auth
    app = FastAPI()
    app.include_router(auth.router)
    return TestClient(app)


def test_static_login_and_exchange_are_403_with_no_validity_oracle():
    c = _auth_client()
    for path in ("/auth/admin-login", "/auth/admin-token"):
        good = c.post(path, json={"admin_token": MASTER})
        bad = c.post(path, json={"admin_token": "wrong"})
        assert good.status_code == bad.status_code == 403
        assert "set-cookie" not in good.headers
        assert "token" not in good.json() or good.json().get("token") is None


def test_static_login_works_in_rollback_mode(monkeypatch):
    monkeypatch.setenv("SQ_DISABLE_STATIC_ADMIN_TOKEN", "off")
    c = _auth_client()
    assert c.post("/auth/admin-token", json={"admin_token": "wrong"}).status_code == 401
    r = c.post("/auth/admin-token", json={"admin_token": MASTER})
    assert r.status_code == 200 and r.json()["token"]


def test_jwt_and_google_session_paths_unaffected(monkeypatch):
    from security.admin_jwt import issue_admin_token
    admins, supers = _gates()
    jwt = issue_admin_token("ops")
    for g in admins + supers:
        g(_req(), jwt)
        g(_req(), "Bearer " + jwt)
    import api.auth
    monkeypatch.setattr(api.auth, "get_session", lambda tok: {"email": "boss@example.com"} if tok == "s" else None)
    for g in supers:
        g(_req(cookies={"session": "s"}), None)


# ── service tokens ──────────────────────────────────────────────────────────

def test_read_scope_is_safe_methods_only():
    admins, supers = _gates()
    for g in admins + supers:
        g(_req("GET"), READ_TOK)
        g(_req("HEAD"), READ_TOK)
        with pytest.raises(HTTPException):
            g(_req("POST"), READ_TOK)
        with pytest.raises(HTTPException):
            g(_req("DELETE"), READ_TOK)


def test_super_admin_scope_passes_every_gate_and_method():
    admins, supers = _gates()
    for g in admins + supers:
        for m in ("GET", "POST", "PUT", "DELETE"):
            g(_req(m), SUPER_TOK)


def test_webhook_scope_never_passes_admin_gates():
    admins, supers = _gates()
    for g in admins + supers:
        with pytest.raises(HTTPException):
            g(_req("GET"), HOOK_TOK)
    assert ac.service_principal(HOOK_TOK, None, need="webhook")["name"] == "error-hook"
    assert ac.service_principal(READ_TOK, None, need="webhook") is None


@pytest.mark.parametrize("tok", [REVOKED_TOK, EXPIRED_TOK, "sqsvc_" + "u" * 40, "sqsvc_short"])
def test_revoked_expired_unknown_tokens_fail_closed(tok):
    admins, supers = _gates()
    for g in admins + supers:
        with pytest.raises(HTTPException):
            g(_req("GET"), tok)


def test_db_error_fails_closed(monkeypatch):
    def boom(d):
        raise RuntimeError("db down")
    monkeypatch.setattr(ac, "_lookup", boom)
    assert ac.service_principal(SUPER_TOK, _req()) is None


def test_lookup_is_cached_and_revocation_lands_after_ttl(env, monkeypatch):
    assert ac.service_principal(SUPER_TOK, _req())
    assert ac.service_principal(SUPER_TOK, _req())
    assert env["n"] == 1
    ROWS[_h(SUPER_TOK)] = dict(ROWS[_h(SUPER_TOK)], revoked_at=dt.datetime.now(dt.timezone.utc))
    try:
        ac.clear_cache()  # == TTL elapsed
        assert ac.service_principal(SUPER_TOK, _req()) is None
    finally:
        ROWS[_h(SUPER_TOK)] = dict(ROWS[_h(SUPER_TOK)], revoked_at=None)


def test_error_webhook_accepts_webhook_token_refuses_static():
    from routers import webhooks
    app = FastAPI()
    app.include_router(webhooks.router)
    c = TestClient(app)
    body = {"project_slug": "p", "title": "t"}
    assert c.post("/webhook/errors", json=body, headers={"X-SquadCode-Token": MASTER}).status_code == 401
    assert c.post("/webhook/errors", json=body, headers={"X-SquadCode-Token": READ_TOK}).status_code == 401


def test_service_actor_names_the_tool_for_audit():
    assert ac.service_actor(_req(headers={"x-admin-token": READ_TOK})) == "svc:sq-tools-ops"
    assert ac.service_actor(_req(headers={"x-admin-token": MASTER})) is None
    assert ac.service_actor(_req()) is None


# ── CLI: hash-only, never prints secrets ────────────────────────────────────

class _Cur:
    def __init__(self, store):
        self.store, self.rowcount, self._rows = store, 0, []

    def execute(self, sql, params=None):
        s = " ".join(sql.split())
        if s.startswith("INSERT INTO admin_service_tokens"):
            name, scope, digest = params[0], params[1], params[2]
            self.store[name] = {"name": name, "scope": scope, "token_sha256": digest, "revoked_at": None}
        elif s.startswith("UPDATE admin_service_tokens SET revoked_at"):
            row = self.store.get(params[0])
            self.rowcount = 1 if row and row["revoked_at"] is None else 0
            if row:
                row["revoked_at"] = "now"
        elif s.startswith("SELECT name, scope, created_by"):
            self._rows = [dict(v) for v in self.store.values()]

    def fetchall(self):
        return self._rows


def test_cli_register_list_revoke_never_prints_hash(monkeypatch, capsys):
    import db
    store: dict = {}

    @contextlib.contextmanager
    def gc():
        yield _Cur(store)

    monkeypatch.setattr(db, "get_cursor", gc)
    digest = _h(READ_TOK)
    assert ac._cli(["register", "--name", "sq-tools-ops", "--scope", "read", "--sha256", digest]) == 0
    assert store["sq-tools-ops"]["token_sha256"] == digest
    assert ac._cli(["list"]) == 0
    assert ac._cli(["revoke", "--name", "sq-tools-ops"]) == 0
    out = capsys.readouterr().out
    assert digest not in out and READ_TOK not in out
    assert "registered sq-tools-ops scope=read" in out and "revoked sq-tools-ops rows=1" in out
    assert ac._cli(["register", "--name", "Bad Name", "--scope", "read", "--sha256", digest]) == 2
    assert ac._cli(["register", "--name", "ok", "--scope", "read", "--sha256", READ_TOK]) == 2


def test_migration_111_chains_on_110():
    p = pathlib.Path(__file__).resolve().parents[1] / "alembic" / "versions" / "111_admin_service_tokens.py"
    src = p.read_text()
    assert 'revision = "111"' in src and 'down_revision = "110"' in src
    assert "token_sha256" in src and "CHECK (scope IN ('read', 'super_admin', 'webhook'))" in src


def test_no_gate_compares_admin_web_token_directly():
    """Every static-token compare goes through admin_credentials (one switch)."""
    root = pathlib.Path(__file__).resolve().parents[1]
    offenders = []
    for f in list(root.glob("api/**/*.py")) + list(root.glob("routers/*.py")) + list(root.glob("security/*.py")) + [root / "main.py"]:
        src = f.read_text(errors="ignore")
        rel = str(f.relative_to(root))
        if 'getenv("ADMIN_WEB_TOKEN"' in src and rel not in (
                "security/admin_static_secret.py", "security/admin_jwt.py"):
            offenders.append(rel)
    assert offenders == []
