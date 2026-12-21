"""W1 small-items #3 - internal/shared-secret checks are constant-time and
fail closed (WhatsApp bridge, /webhook/errors, /api/ops/deploy_event,
workspace tokens). No DB, no network."""
from __future__ import annotations

import hmac

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

pytestmark = pytest.mark.unit


@pytest.fixture
def wa_client(monkeypatch):
    import workspace.store as store
    from api import admin
    calls = []
    monkeypatch.setattr(store, "read_file", lambda *a: calls.append(("read", a)) or "blob")
    monkeypatch.setattr(store, "write_file", lambda *a: calls.append(("write", a)))
    monkeypatch.setattr(store, "delete_file", lambda *a: calls.append(("delete", a)))
    app = FastAPI()
    app.get("/api/internal/wa-auth/{session_id}/{key}")(admin.wa_auth_get)
    app.put("/api/internal/wa-auth/{session_id}/{key}")(admin.wa_auth_set)
    app.delete("/api/internal/wa-auth/{session_id}/{key}")(admin.wa_auth_delete)
    return TestClient(app), calls


@pytest.mark.parametrize("hdr", [{}, {"x-wa-secret": ""}, {"x-wa-secret": "nope"}, {"x-wa-secret": "s3cret "}])
def test_wa_auth_rejects_wrong_secret(wa_client, monkeypatch, hdr):
    monkeypatch.setenv("INTERNAL_WA_SECRET", "s3cret")
    client, calls = wa_client
    assert client.get("/api/internal/wa-auth/s/k", headers=hdr).status_code == 401
    assert client.put("/api/internal/wa-auth/s/k", headers=hdr, json={"content": "x"}).status_code == 401
    assert client.delete("/api/internal/wa-auth/s/k", headers=hdr).status_code == 401
    assert calls == []


def test_wa_auth_unset_secret_rejects_empty_header(wa_client, monkeypatch):
    monkeypatch.setenv("INTERNAL_WA_SECRET", "")
    client, calls = wa_client
    assert client.get("/api/internal/wa-auth/s/k", headers={"x-wa-secret": ""}).status_code == 401
    assert calls == []


def test_wa_auth_accepts_right_secret(wa_client, monkeypatch):
    monkeypatch.setenv("INTERNAL_WA_SECRET", "s3cret")
    client, calls = wa_client
    hdr = {"x-wa-secret": "s3cret"}
    assert client.get("/api/internal/wa-auth/s/k", headers=hdr).json() == {"content": "blob"}
    assert client.put("/api/internal/wa-auth/s/k", headers=hdr, json={"content": "x"}).status_code == 200
    assert client.delete("/api/internal/wa-auth/s/k", headers=hdr).status_code == 200
    assert [c[0] for c in calls] == ["read", "write", "delete"]


def test_wa_secret_check_uses_compare_digest(wa_client, monkeypatch):
    monkeypatch.setenv("INTERNAL_WA_SECRET", "s3cret")
    seen = []
    real = hmac.compare_digest
    monkeypatch.setattr(hmac, "compare_digest", lambda a, b: seen.append(1) or real(a, b))
    client, _ = wa_client
    client.get("/api/internal/wa-auth/s/k", headers={"x-wa-secret": "s3cret"})
    assert seen


@pytest.mark.parametrize("module", ["api.admin", "routers.auth"])
def test_workspace_token_resolution(monkeypatch, module):
    import importlib

    from identity import resolver
    mod = importlib.import_module(module)
    monkeypatch.setattr(resolver, "load_json", lambda name: {"ws1": {"admin_token": "ws-tok"}, "ws2": {}})
    monkeypatch.setenv("ADMIN_WEB_TOKEN", "master")
    # squad-core: the static master token is accepted by default (first-run
    # login); SQ_DISABLE_STATIC_ADMIN_TOKEN=on refuses it.
    monkeypatch.setenv("SQ_DISABLE_STATIC_ADMIN_TOKEN", "on")
    with pytest.raises(HTTPException):
        mod._resolve_workspace_from_token("master")
    assert mod._resolve_workspace_from_token("ws-tok") == "ws1"
    monkeypatch.setenv("SQ_DISABLE_STATIC_ADMIN_TOKEN", "off")
    assert mod._resolve_workspace_from_token("master") is None
    for bad in ("", "nope", "ws-to"):
        with pytest.raises(HTTPException):
            mod._resolve_workspace_from_token(bad)
    # unset master must NOT make an empty token super-admin
    monkeypatch.setenv("ADMIN_WEB_TOKEN", "")
    with pytest.raises(HTTPException):
        mod._resolve_workspace_from_token("")


