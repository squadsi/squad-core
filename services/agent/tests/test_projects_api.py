"""test_projects_api — /api/initiatives is invisible (404) unless Projects is
live for the caller (R9.2), and every call is tenant-scoped (R9.3)."""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api import initiatives as api
from api.auth import require_auth
from initiatives import store

T = "tenant_aca"


@pytest.fixture
def client(monkeypatch):
    m = {"v": "off"}
    import flags.service as fs
    monkeypatch.setattr(fs, "get", lambda key, tenant_id=None, user_id=None, default=None, **k:
                        m["v"] if key == "projects_mode" and tenant_id == T else default)
    monkeypatch.delenv("SQ_PROJECTS_OPTIN_USERS", raising=False)
    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[require_auth] = lambda: {"id": "sess_1", "user_id": "u1",
                                                      "tenant_id": T}
    monkeypatch.setattr(store, "get_user", lambda uid, t: {"id": uid, "tenant_id": t,
                                                          "role": "owner"} if uid == "u1"
                        else None)
    return TestClient(app), m


def test_on_create_uses_session_user_not_session_id(client, monkeypatch):
    c, m = client
    m["v"] = "on"
    seen = {}

    def fake_create(**kw):
        seen.update(kw)
        return {"id": "ini_9", "name": kw["name"], "kind": kw["kind"], "status": "kickoff",
                "repos": []}

    monkeypatch.setattr(store, "create", fake_create)
    r = c.post("/api/initiatives", json={"name": "Payments", "kind": "new", "repos": ["p1"]})
    assert r.status_code == 200 and r.json()["id"] == "ini_9"
    assert seen["creator"]["id"] == "u1" and seen["tenant_id"] == T


def test_on_errors_map_to_http(client, monkeypatch):
    c, m = client
    m["v"] = "on"

    def refuse(**kw):
        raise store.StoreError("not_accountable")

    monkeypatch.setattr(store, "create", refuse)
    assert c.post("/api/initiatives", json={"name": "P"}).status_code == 403
    monkeypatch.setattr(store, "get", lambda t, iid: None)
    assert c.get("/api/initiatives/ini_nope").status_code == 404
