"""2026-07-11 cross-tenant sweep — proves the tenant guards added to
api/admin.py actually block a logged-in customer of tenant A from
reading/mutating tenant B's project, and that super admin still sees all.

Pure-logic unit tests: the guards read tenant from the session cookie via
api.auth.get_session and the project→tenant map via load_json("projects"),
both monkeypatched here so no DB/network is touched.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException


class _FakeURL:
    def __init__(self, path=""):
        self.path = path


def _req(session_token=None):
    """Minimal stand-in for starlette Request as the guards use it."""
    cookies = {"session": session_token} if session_token else {}
    return SimpleNamespace(
        cookies=cookies,
        headers={},
        url=_FakeURL("/api/x"),
        query_params={},
    )


@pytest.fixture()
def admin(monkeypatch):
    from api import admin as _admin

    # tenant map: tokens "sessA"→tenant A, "sessB"→tenant B, else None
    def _fake_get_session(tok):
        return {"tenant_id": {"sessA": "tenantA", "sessB": "tenantB"}.get(tok)}

    import api.auth as _auth
    monkeypatch.setattr(_auth, "get_session", _fake_get_session, raising=False)

    # project P1 belongs to tenant B; P_A belongs to tenant A
    projects = {
        "P1":  {"name": "victim", "tenant_id": "tenantB"},
        "P_A": {"name": "mine",   "tenant_id": "tenantA"},
    }
    workspaces = {"W1": {"tenant_id": "tenantB"}}
    monkeypatch.setattr(
        _admin, "load_json",
        lambda kind: {"projects": projects, "workspaces": workspaces}.get(kind, {}),
    )
    return _admin


def test_customer_A_cannot_read_tenant_B_project(admin):
    with pytest.raises(HTTPException) as ei:
        admin.require_project_in_tenant(_req("sessA"), "P1")
    assert ei.value.status_code == 403


def test_customer_A_can_read_own_project(admin):
    proj = admin.require_project_in_tenant(_req("sessA"), "P_A")
    assert proj["name"] == "mine"


def test_super_admin_bypasses_tenant_check(admin):
    # no session cookie → get_tenant_id_from_session returns None → super admin
    proj = admin.require_project_in_tenant(_req(None), "P1")
    assert proj["name"] == "victim"


def test_missing_project_is_404(admin):
    with pytest.raises(HTTPException) as ei:
        admin.require_project_in_tenant(_req("sessA"), "does-not-exist")
    assert ei.value.status_code == 404


def test_workspace_guard_blocks_cross_tenant(admin):
    with pytest.raises(HTTPException) as ei:
        admin.require_workspace_in_tenant(_req("sessA"), "W1")
    assert ei.value.status_code == 403


def test_query_scope_customer_without_project_id_is_400(admin):
    # a customer hitting /api/audit with no project_id would otherwise get
    # every tenant's rows — must be rejected, not silently global.
    with pytest.raises(HTTPException) as ei:
        admin.require_project_query_scope(_req("sessA"), None)
    assert ei.value.status_code == 400


def test_query_scope_customer_with_own_project_ok(admin):
    admin.require_project_query_scope(_req("sessA"), "P_A")  # no raise


def test_query_scope_customer_with_foreign_project_403(admin):
    with pytest.raises(HTTPException) as ei:
        admin.require_project_query_scope(_req("sessA"), "P1")
    assert ei.value.status_code == 403


def test_query_scope_super_admin_unrestricted(admin):
    admin.require_project_query_scope(_req(None), None)  # no raise — global view
