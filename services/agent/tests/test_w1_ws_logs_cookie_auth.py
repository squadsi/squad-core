"""W1 small-items #6 - /ws/logs uses cookie auth (no ?token= in the URL) and
the workspace "health share link" (/status?token=<plaintext workspace token>)
is gone."""
from __future__ import annotations

import pathlib
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from api import ops

pytestmark = pytest.mark.unit

AGENT = pathlib.Path(__file__).resolve().parents[1]


def _ws(cookies=None, origin=None, host="app.test", header=None):
    headers = {"host": host}
    if origin:
        headers["origin"] = origin
    if header:
        headers["x-admin-token"] = header
    return SimpleNamespace(headers=headers, cookies=cookies or {})


@pytest.fixture
def env(monkeypatch):
    from api import auth as auth_mod
    sessions = {"s-super": {"email": "ops@squadcode.test"}, "s-user": {"email": "user@x.test"}}
    monkeypatch.setattr(auth_mod, "get_session", lambda t: sessions.get(t))
    monkeypatch.setenv("SQ_SUPER_ADMIN_EMAILS", "ops@squadcode.test")
    monkeypatch.setenv("ADMIN_WEB_TOKEN", "master")
    monkeypatch.setenv("SQ_DISABLE_STATIC_ADMIN_TOKEN", "off")  # legacy/rollback mode
    monkeypatch.setenv("CORS_ORIGINS", "https://app.test")
    import security.admin_jwt as aj
    monkeypatch.setattr(aj, "verify_admin_jwt", lambda t: {"role": "admin"} if t == "good-jwt" else None)


def test_anonymous_rejected(env):
    assert ops.ws_is_super_admin(_ws()) is False


def test_super_admin_session_cookie_accepted(env):
    assert ops.ws_is_super_admin(_ws({"session": "s-super"})) is True


def test_non_super_session_rejected(env):
    assert ops.ws_is_super_admin(_ws({"session": "s-user"})) is False


def test_admin_jwt_cookie_accepted(env):
    assert ops.ws_is_super_admin(_ws({"admin_token": "good-jwt"})) is True
    assert ops.ws_is_super_admin(_ws({"admin_token": "bad-jwt"})) is False


def test_static_master_cookie_respects_disable_flag(env, monkeypatch):
    assert ops.ws_is_super_admin(_ws({"admin_token": "master"})) is True
    monkeypatch.setenv("SQ_DISABLE_STATIC_ADMIN_TOKEN", "true")
    assert ops.ws_is_super_admin(_ws({"admin_token": "master"})) is False
    monkeypatch.delenv("SQ_DISABLE_STATIC_ADMIN_TOKEN")  # squad-core default = accepted (off)
    assert ops.ws_is_super_admin(_ws({"admin_token": "master"})) is True


def test_cross_site_origin_rejected_even_with_valid_cookie(env):
    assert ops.ws_is_super_admin(_ws({"session": "s-super"}, origin="https://evil.test")) is False
    assert ops.ws_is_super_admin(_ws({"session": "s-super"}, origin="https://app.test")) is True


def test_url_token_no_longer_authenticates(env):
    app = FastAPI()
    app.add_api_websocket_route("/ws/logs", ops.ws_logs)
    client = TestClient(app)
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/ws/logs?token=master") as ws:
            ws.receive_json()
    assert exc.value.code == 4001


def test_workspace_share_link_endpoints_removed():
    from api import admin
    paths = {getattr(r, "path", "") for r in admin.router.routes}
    assert "/api/workspaces/{wid}/token" not in paths


def test_health_page_does_not_read_a_url_token():
    html = (AGENT / "admin/static/health.html").read_text(encoding="utf-8")
    assert "location.search" not in html
