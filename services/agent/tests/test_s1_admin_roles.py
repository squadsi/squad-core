"""S1 (backend.md): admin endpoints require a tenant-ADMIN session.

Role matrix over the REAL role lookup (security/admin_roles._lookup_tenant_role)
against a fake DB cursor, plus PUT /api/settings/tenant schema allowlist +
audit. No database: api.auth.get_session and db.get_cursor are faked.
"""
from __future__ import annotations

import contextlib

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

pytestmark = pytest.mark.unit

TENANTS = {
    "t_a": {"owner_id": "u_owner", "owner_email": "owner@a.example", "settings": {"log_mode": "normal",
                                                                                   "features": {"x": True}}},
    "t_b": {"owner_id": "u_owner_b", "owner_email": "owner@b.example", "settings": {}},
}
USERS = {
    "u_owner": {"role": "owner", "tenant_id": "t_a"},
    "u_super_admin": {"role": "super_admin", "tenant_id": "t_a"},
    "u_senior_reviewer": {"role": "senior_reviewer", "tenant_id": "t_a"},
    "u_reviewer": {"role": "reviewer", "tenant_id": "t_a"},
    "u_feature_enabler": {"role": "feature_enabler", "tenant_id": "t_a"},
    "u_tech_support": {"role": "tech_support", "tenant_id": "t_a"},
    # an owner of tenant B who somehow holds a session scoped to tenant A
    "u_owner_b": {"role": "owner", "tenant_id": "t_b"},
    # tenant owner by email only (users.role says tech_support)
    "u_mail_owner": {"role": "tech_support", "tenant_id": "t_b"},
}
SESSIONS = {f"s-{uid}": {"user_id": uid, "tenant_id": u["tenant_id"], "email": f"{uid}@x.example"}
            for uid, u in USERS.items()}
SESSIONS["s-cross"] = {"user_id": "u_owner_b", "tenant_id": "t_a", "email": "owner@b.example"}
SESSIONS["s-mail-owner"] = {"user_id": "u_mail_owner", "tenant_id": "t_b", "email": "Owner@B.example"}
SESSIONS["s-platform"] = {"user_id": "u_tech_support", "tenant_id": "t_a", "email": "boss@example.com"}
AUDIT: list = []


class _Cur:
    def __init__(self, fail=False):
        self.fail, self._row = fail, None

    def execute(self, sql, params=()):
        if self.fail:
            raise RuntimeError("db down")
        s = " ".join(sql.split())
        if s.startswith("SELECT owner_id, owner_email FROM tenants"):
            t = TENANTS.get(params[0])
            self._row = {"owner_id": t["owner_id"], "owner_email": t["owner_email"]} if t else None
        elif s.startswith("SELECT role, tenant_id FROM users"):
            self._row = USERS.get(params[0])
        elif s.startswith("SELECT settings FROM tenants"):
            t = TENANTS.get(params[0])
            self._row = {"settings": dict(t["settings"])} if t else None
        elif s.startswith("UPDATE tenants SET settings"):
            patch, removed, tid = params
            cur = dict(TENANTS[tid]["settings"])
            cur.update(patch.adapted)
            for k in removed:
                cur.pop(k, None)
            TENANTS[tid]["settings"] = cur
            self._row = {"settings": cur}
        else:
            raise AssertionError(f"unexpected SQL {s[:80]}")

    def fetchone(self):
        return self._row


@pytest.fixture()
def env(monkeypatch):
    import api.auth
    import db
    import security.admin_roles as ar
    ar.clear_cache()
    monkeypatch.setenv("SQ_SUPER_ADMIN_EMAILS", "boss@example.com")
    monkeypatch.setenv("ADMIN_WEB_TOKEN", "master-token-for-test")
    # static-token legs below run in the ROLLBACK mode (default on since 2026-11-09)
    monkeypatch.setenv("SQ_DISABLE_STATIC_ADMIN_TOKEN", "off")
    monkeypatch.setattr(api.auth, "get_session", lambda tok: SESSIONS.get(tok))
    state = {"fail": False}

    @contextlib.contextmanager
    def fake_cursor(*a, **k):
        yield _Cur(state["fail"])
    monkeypatch.setattr(db, "get_cursor", fake_cursor)
    import audit.logger
    AUDIT.clear()
    monkeypatch.setattr(audit.logger, "log", lambda action, **kw: AUDIT.append((action, kw)))
    TENANTS["t_a"]["settings"] = {"log_mode": "normal", "features": {"x": True}}
    yield state
    ar.clear_cache()


def _req(cookie=None, header=None):
    headers = []
    if cookie:
        headers.append((b"cookie", f"session={cookie}".encode()))
    return Request({"type": "http", "method": "GET", "path": "/api/x", "headers": headers}), header


ADMIN = {"u_owner", "u_super_admin"}


@pytest.mark.parametrize("uid", sorted(USERS))
def test_role_matrix_both_gate_copies(env, uid):
    from api.admin import verify_admin_token as v1
    from routers.auth import verify_admin_token as v2
    expect_ok = uid in ADMIN or uid in ("u_owner_b",)  # u_owner_b owns its own tenant t_b
    for v in (v1, v2):
        req, hdr = _req(f"s-{uid}")
        if expect_ok:
            v(req, hdr)
        else:
            with pytest.raises(HTTPException) as e:
                v(req, hdr)
            assert e.value.status_code == 403


def test_admin_roles_derived_from_permissions():
    from security.admin_roles import ADMIN_ROLES
    assert ADMIN_ROLES == {"owner", "super_admin"}


def test_admin_role_of_other_tenant_does_not_cross(env):
    from api.admin import verify_admin_token
    req, _ = _req("s-cross")
    with pytest.raises(HTTPException) as e:
        verify_admin_token(req, None)
    assert e.value.status_code == 403


def test_tenant_owner_by_verified_email_passes(env):
    from api.admin import verify_admin_token
    verify_admin_token(*_req("s-mail-owner"))


def test_platform_super_admin_email_passes(env):
    from api.admin import verify_admin_token
    verify_admin_token(*_req("s-platform"))


def test_internal_service_token_still_passes(env):
    from api.admin import verify_admin_token
    from routers.auth import verify_admin_token as v2
    for v in (verify_admin_token, v2):
        v(_req()[0], "master-token-for-test")
        v(_req()[0], "Bearer master-token-for-test")
        # a member session + valid service token is still the service
        v(_req("s-u_tech_support")[0], "master-token-for-test")
        with pytest.raises(HTTPException) as e:
            v(_req()[0], "wrong")
        assert e.value.status_code == 401
        with pytest.raises(HTTPException) as e:
            v(_req()[0], None)
        assert e.value.status_code == 401


def test_db_error_fails_closed(env):
    from api.admin import verify_admin_token
    env["fail"] = True
    with pytest.raises(HTTPException) as e:
        verify_admin_token(*_req("s-u_owner"))
    assert e.value.status_code == 403


# ── PUT /api/settings/tenant ───────────────────────────────────────────

@pytest.fixture()
def client(env):
    import api.admin as admin
    a = FastAPI()
    a.include_router(admin.router)

    def make(session=None):
        c = TestClient(a, raise_server_exceptions=False)
        if session:
            c.cookies.set("session", session)
        return c
    return make


def test_owner_can_save_portal_settings(client):
    r = client("s-u_owner").put("/api/settings/tenant", json={"log_mode": "verbose", "max_retries": 5})
    assert r.status_code == 200, r.text
    assert r.json()["log_mode"] == "verbose" and r.json()["max_retries"] == 5
    assert AUDIT and AUDIT[-1][0] == "tenant_settings_update"
    kw = AUDIT[-1][1]
    assert kw["target"] == "t_a" and kw["actor"] == "u_owner@x.example"
    assert kw["details"]["changes"]["log_mode"] == {"old": "normal", "new": "verbose"}


@pytest.mark.parametrize("body", [
    {"features": {"clarification": True}},
    {"engine_version": "v1"},
    {"prompt_variants": {"spec": "../../etc/passwd"}},
    {"log_mode": "verbose", "evil": 1},
])
def test_unknown_keys_rejected_and_nothing_written(client, body):
    before = dict(TENANTS["t_a"]["settings"])
    r = client("s-u_owner").put("/api/settings/tenant", json=body)
    assert r.status_code == 422, r.text
    assert TENANTS["t_a"]["settings"] == before
    assert AUDIT == []


@pytest.mark.parametrize("body", [
    {"log_mode": "loud"}, {"max_retries": 0}, {"max_retries": "3"}, {"notify_ci": "yes"},
    {"max_retries": True}, {"cross_project_approval_threshold": 100}, {"execution_mode": 1},
])
def test_bad_types_rejected(client, body):
    assert client("s-u_owner").put("/api/settings/tenant", json=body).status_code == 422


def test_non_object_body_rejected(client):
    assert client("s-u_owner").put("/api/settings/tenant", json=[1]).status_code == 422
    assert client("s-u_owner").put("/api/settings/tenant", json={}).status_code == 422


def test_null_removes_key(client):
    r = client("s-u_owner").put("/api/settings/tenant", json={"log_mode": None})
    assert r.status_code == 200, r.text
    assert "log_mode" not in r.json() and r.json()["features"] == {"x": True}


@pytest.mark.parametrize("uid", ["u_tech_support", "u_reviewer", "u_feature_enabler", "u_senior_reviewer"])
def test_member_cannot_change_settings(client, uid):
    r = client(f"s-{uid}").put("/api/settings/tenant", json={"log_mode": "debug"})
    assert r.status_code == 403
    assert TENANTS["t_a"]["settings"]["log_mode"] == "normal"


def test_token_caller_must_name_tenant(client):
    c = client()
    h = {"x-admin-token": "master-token-for-test"}
    assert c.put("/api/settings/tenant", json={"log_mode": "debug"}, headers=h).status_code == 400
    r = c.put("/api/settings/tenant?tenant_id=t_b", json={"log_mode": "debug"}, headers=h)
    assert r.status_code == 200 and TENANTS["t_b"]["settings"]["log_mode"] == "debug"
    assert AUDIT[-1][1]["actor"] == "admin-token"
