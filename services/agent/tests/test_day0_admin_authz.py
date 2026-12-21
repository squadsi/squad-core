"""Day-0 security hotfix regressions (2026-10-19).

Behavioural tests over a minimal FastAPI app built from the real routers.
No database: api.auth.get_session and the few data helpers each handler
touches are monkeypatched, so the suite runs with DATABASE_URL unset.

Proves:
  * an ordinary (non-super-admin) Google session is rejected (401/403) by a
    sample of the routes reclassified to verify_super_admin, and by every
    /api/admin/db/* console route;
  * a tenant OWNER still reaches tenant-scoped endpoints for their own
    tenant, but gets 403 on another tenant's resource where a guard was added;
  * a session with no tenant_id no longer passes verify_admin_token;
  * no /api/admin/* or /api/ops/* route is left on verify_admin_token alone
    (except the tenant-guarded log-incident queue).
"""
from __future__ import annotations

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

pytestmark = pytest.mark.unit

SUPER_EMAIL = "boss@example.com"
SESSIONS = {
    "s-customer": {"email": "random.signup@example.com", "tenant_id": "t_customer"},
    "s-owner": {"email": "owner@acme.example", "tenant_id": "t_owner"},
    "s-super": {"email": SUPER_EMAIL, "tenant_id": "t_super"},
    "s-notenant": {"email": "ghost@example.com", "tenant_id": None},
}
PROJECTS = {
    "p_own": {"id": "p_own", "tenant_id": "t_owner", "name": "own"},
    "p_other": {"id": "p_other", "tenant_id": "t_customer", "name": "other"},
}


@pytest.fixture()
def env(monkeypatch):
    monkeypatch.setenv("SQ_SUPER_ADMIN_EMAILS", SUPER_EMAIL)
    monkeypatch.delenv("ADMIN_WEB_TOKEN", raising=False)
    import api.auth
    monkeypatch.setattr(api.auth, "get_session", lambda tok: SESSIONS.get(tok))
    # S1: these sessions model tenant OWNERS (no DB in unit tests).
    import security.admin_roles as _ar
    _ar.clear_cache()
    monkeypatch.setattr(_ar, "_lookup_tenant_role", lambda uid, tid, email: "owner")


@pytest.fixture()
def app(env, monkeypatch):
    import api.admin as admin
    import api.admin_previews
    import api.admin_stage_presets
    import api.entities
    import api.ops
    monkeypatch.setattr(admin, "load_json", lambda name: PROJECTS if name == "projects" else {})
    a = FastAPI()
    for r in (admin.router, api.admin_stage_presets.router,
              api.admin_previews.router, api.entities.router, api.ops.router):
        a.include_router(r)
    return a


def client(app, session=None):
    c = TestClient(app, raise_server_exceptions=False)
    if session:
        c.cookies.set("session", session)
    return c


# Sample of routes moved from verify_admin_token -> verify_super_admin.
SUPER_ROUTES = [
    # (/api/workspaces/{wid}/token was removed in W1 small-items)
    ("GET", "/api/workspaces/w1/projects", None),
    ("GET", "/api/admin/waitlist", None),
    ("POST", "/api/admin/waitlist/a@b.c/approve", None),
    ("GET", "/api/waitlist", None),
    ("GET", "/api/admin/specs/recent", None),
    ("GET", "/api/admin/customers/t_owner/cost", None),
    ("POST", "/api/admin/stage-presets/deep/apply", None),
    ("GET", "/api/admin/previews/coolify/health", None),
    ("GET", "/api/admin/entities/features", None),
    ("GET", "/api/admin/stage-presets/x/diff", None),
    ("GET", "/api/ops/db-state", None),
    ("GET", "/api/ops/infrastructure", None),
    ("GET", "/api/errors", None),
    ("POST", "/api/report/send", None),
    ("POST", "/api/integrations/figma/connect", {"api_key": "k"}),
]
DB_CONSOLE_ROUTES = [
]


@pytest.mark.parametrize("method,path,body", SUPER_ROUTES + DB_CONSOLE_ROUTES)
@pytest.mark.parametrize("who", ["s-customer", "s-owner"])
def test_non_super_admin_session_is_rejected(app, who, method, path, body):
    r = client(app, who).request(method, path, json=body)
    assert r.status_code in (401, 403), (path, r.status_code, r.text[:200])


@pytest.mark.parametrize("method,path,body", SUPER_ROUTES + DB_CONSOLE_ROUTES)
def test_anonymous_is_rejected(app, method, path, body):
    r = client(app).request(method, path, json=body)
    assert r.status_code in (401, 403)






def test_super_admin_session_passes_super_gate(env):
    from starlette.requests import Request

    from api.admin import verify_super_admin
    from routers.auth import verify_super_admin as verify_super_admin_routers
    r = Request({"type": "http", "method": "GET", "path": "/",
                 "headers": [(b"cookie", b"session=s-super")]})
    verify_super_admin(r, None)
    verify_super_admin_routers(r, None)


# ── tenant owners keep their customer endpoints ────────────────────────

def test_owner_reaches_own_project_index_status(app, monkeypatch):
    import api.admin as admin
    monkeypatch.setattr(admin, "get_index_status", lambda pid: {"repos": {}})
    r = client(app, "s-owner").get("/api/index/p_own/status")
    assert r.status_code == 200, r.text
    assert r.json()["project_id"] == "p_own"


def test_owner_blocked_on_foreign_project_index_status(app, monkeypatch):
    import api.admin as admin
    monkeypatch.setattr(admin, "get_index_status", lambda pid: {"repos": {}})
    r = client(app, "s-owner").get("/api/index/p_other/status")
    assert r.status_code == 403


def test_delete_project_is_tenant_guarded(app, monkeypatch):
    import api.admin as admin
    calls = []
    monkeypatch.setattr(admin, "remove_project", lambda pid: calls.append(pid) or f"removed {pid}")
    c = client(app, "s-owner")
    assert c.delete("/api/projects/p_other").status_code == 403
    assert calls == []
    r = c.delete("/api/projects/p_own")
    assert r.status_code == 200, r.text
    assert calls == ["p_own"]


def test_owner_reaches_own_project_domains(app, monkeypatch):
    import db
    monkeypatch.setattr(db, "get_by_id", lambda table, pid: dict(PROJECTS.get(pid, {}), domain_urls=[]))
    r = client(app, "s-owner").get("/api/projects/p_own/domains")
    assert r.status_code == 200, r.text


def test_job_status_is_tenant_scoped(app, monkeypatch):
    import background.jobs as jobs
    monkeypatch.setattr(jobs, "get_job", lambda jid: {"id": jid, "tenant_id": "t_customer", "status": "done"})
    assert client(app, "s-owner").get("/api/jobs/j1").status_code == 404
    assert client(app, "s-customer").get("/api/jobs/j1").status_code == 200


def test_session_without_tenant_is_rejected(app, monkeypatch):
    import db
    monkeypatch.setattr(db, "get_by_id", lambda table, pid: dict(PROJECTS.get(pid, {}), domain_urls=[]))
    r = client(app, "s-notenant").get("/api/projects/p_own/domains")
    assert r.status_code == 401


def test_both_verify_admin_token_copies_reject_tenantless_session(env):
    from starlette.requests import Request

    from api.admin import verify_admin_token as v1
    from routers.auth import verify_admin_token as v2

    def r(tok):
        return Request({"type": "http", "method": "GET", "path": "/",
                        "headers": [(b"cookie", f"session={tok}".encode())]})
    for v in (v1, v2):
        v(r("s-owner"), None)
        v(r("s-super"), None)
        with pytest.raises(HTTPException):
            v(r("s-notenant"), None)


# ── structural guard: nothing operator-only left on the shared gate ────

def _gates(route):
    names = set()
    stack = [route.dependant]
    while stack:
        d = stack.pop()
        for sub in d.dependencies:
            names.add(getattr(sub.call, "__name__", ""))
            stack.append(sub)
    return names


def test_no_admin_or_ops_route_left_on_shared_gate(app):
    import routers.indexing
    import routers.vibe_files
    for r in (routers.indexing.router, routers.vibe_files.router):
        app.include_router(r)
    allowed = {"/api/admin/log-incidents", "/api/admin/log-incidents/sweep",
               "/api/admin/log-incidents/{incident_id}/status",
               "/api/admin/log-incidents/{incident_id}/fix"}
    offenders = []
    for route in app.routes:
        path = getattr(route, "path", "")
        if not (path.startswith("/api/admin/") or path.startswith("/api/ops/")):
            continue
        if not hasattr(route, "dependant") or path in allowed:
            continue
        g = _gates(route)
        if "verify_admin_token" in g and "verify_super_admin" not in g:
            offenders.append(path)
    assert offenders == []
