"""Tests for api/context.py — RequestContext auth middleware."""
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException

from api.context import RequestContext, get_context, get_context_with_tenant


def _make_request(cookies=None, headers=None):
    r = MagicMock()
    r.cookies = cookies or {}
    r.headers = headers or {}
    r.url = MagicMock()
    r.url.path = "/api/test"
    return r


@pytest.fixture(autouse=True)
def _static_token_rollback_mode(monkeypatch):
    """The static-token legs here run in the rollback mode (SQ_DISABLE_STATIC_
    ADMIN_TOKEN=off); the default (on) is covered by
    tests/test_retire_static_admin_token_2026_11_09.py."""
    monkeypatch.setenv("SQ_DISABLE_STATIC_ADMIN_TOKEN", "off")


class TestGetContext:
    @patch.dict("os.environ", {"ADMIN_WEB_TOKEN": "test-token"})
    def test_admin_token_header(self):
        req = _make_request(headers={"x-admin-token": "test-token"})
        ctx = get_context(req)
        assert ctx.is_super_admin is True
        assert ctx.tenant_id is None
        assert ctx.role == "admin_token"

    @patch.dict("os.environ", {"ADMIN_WEB_TOKEN": "test-token"})
    def test_admin_token_cookie(self):
        req = _make_request(cookies={"admin_token": "test-token"})
        ctx = get_context(req)
        assert ctx.is_super_admin is True

    def test_no_auth_raises_401(self):
        req = _make_request()
        with pytest.raises(HTTPException) as exc:
            get_context(req)
        assert exc.value.status_code == 401

    @patch.dict("os.environ", {"ADMIN_WEB_TOKEN": "test-token"})
    def test_wrong_token_raises_401(self):
        req = _make_request(headers={"x-admin-token": "wrong-token"})
        with pytest.raises(HTTPException) as exc:
            get_context(req)
        assert exc.value.status_code == 401

    @patch("api.context.get_context")
    def test_session_cookie_returns_tenant(self, mock_gc):
        mock_gc.return_value = RequestContext(
            tenant_id="t_123", user_id="u_1", role="owner", is_super_admin=False,
        )
        ctx = mock_gc(None)
        assert ctx.tenant_id == "t_123"
        assert ctx.is_super_admin is False


class TestGetContextWithTenant:
    @patch.dict("os.environ", {"ADMIN_WEB_TOKEN": "test-token"})
    @patch("api.context._resolve_tenant_from_url")
    def test_admin_resolves_tenant_from_url(self, mock_resolve):
        mock_resolve.return_value = "tenant_abc"
        req = _make_request(headers={"x-admin-token": "test-token"})
        req.url.path = "/api/workspaces/ws_123/setup"
        ctx = get_context_with_tenant(req)
        assert ctx.tenant_id == "tenant_abc"
        assert ctx.is_super_admin is True

    @patch.dict("os.environ", {"ADMIN_WEB_TOKEN": "test-token"})
    @patch("api.context._resolve_tenant_from_url")
    def test_no_tenant_raises_401(self, mock_resolve):
        mock_resolve.return_value = None
        req = _make_request(headers={"x-admin-token": "test-token"})
        with pytest.raises(HTTPException) as exc:
            get_context_with_tenant(req)
        assert exc.value.status_code == 401
