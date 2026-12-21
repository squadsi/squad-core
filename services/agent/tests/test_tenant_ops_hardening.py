"""Security hardening regressions (2026-07-05 code audit):
  * cross-tenant IDOR on /api/projects/{pid}/domains — must tenant-scope
  * operator cross-tenant endpoints must require super-admin, not just login

Source-pins over api/admin.py (importing it pulls heavy deps); the file is a
5900-LOC frozen router where behavioral driving isn't practical.
"""
from __future__ import annotations

import pathlib

import pytest

pytestmark = pytest.mark.unit

_SRC = (pathlib.Path(__file__).resolve().parent.parent
        / "api" / "admin.py").read_text()


def _between(anchor: str, nxt: str) -> str:
    """The slice of admin.py from `anchor` up to the next `nxt` marker."""
    i = _SRC.index(anchor)
    j = _SRC.index(nxt, i + len(anchor))
    return _SRC[i:j]


def test_domains_endpoint_is_tenant_scoped():
    # the handler body between the domains route and the next route
    body = _between('"/api/projects/{pid}/domains"', "@router")
    assert "get_tenant_id_required(request)" in body
    assert 'detail="Project belongs to another tenant"' in body
    # the check must sit before the GET short-circuit / the UPDATE
    assert body.index("Project belongs to another tenant") < body.index(
        'request.method == "GET"')


@pytest.mark.parametrize("route", [
    '"/api/admin/approvals/pending"',
    '"/api/admin/sessions/stuck"',
    '"/api/admin/stuck-sessions"',
])
def test_operator_cross_tenant_endpoints_require_super_admin(route):
    # each operator route returns data across ALL tenants → must be super-admin,
    # not verify_admin_token (which is "logged-in", i.e. any customer).
    i = _SRC.index(route)
    window = _SRC[i:i + 200]                 # the decorator + its dependencies=
    assert "verify_super_admin" in window
    assert "verify_admin_token" not in window
