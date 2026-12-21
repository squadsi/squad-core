"""L0 #4: no new legacy raw GitHub PATs in tenant JSON; read path kept."""
from __future__ import annotations

import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

pytestmark = pytest.mark.unit


@pytest.fixture()
def tenants(monkeypatch):
    import api.auth as auth
    store = {"t1": {"id": "t1", "github_token": "", "owner_email": "o@x"}}
    saved = []
    monkeypatch.setattr(auth, "load_json", lambda name: store if name == "tenants" else {})
    monkeypatch.setattr(auth, "save_json", lambda name, data: saved.append(name))
    return store


def _step(token, **extra):
    from api.auth import OnboardingStep, update_onboarding_step
    data = {"token": token} if token is not None else {"method": "github_app"}
    return asyncio.run(update_onboarding_step(OnboardingStep(step="github", data=data),
                                              user={"tenant_id": "t1"}))


def test_onboarding_github_step_does_not_store_a_raw_pat(tenants):
    _step("ghp_raw_pat_value")
    assert tenants["t1"]["github_token"] == ""
    assert tenants["t1"]["github_connected"] is True and tenants["t1"]["onboarding_step"] == 2


def test_onboarding_github_app_step_keeps_existing_pat(tenants):
    tenants["t1"]["github_token"] = "ghp_existing_legacy"
    _step(None)
    assert tenants["t1"]["github_token"] == "ghp_existing_legacy"  # not wiped either


def test_settings_github_token_endpoint_is_gone(monkeypatch):
    import api.admin as admin
    import security.admin_roles as ar
    monkeypatch.setattr(ar, "verify_admin_request", lambda req, tok: None)
    a = FastAPI()
    a.include_router(admin.router)
    r = TestClient(a).post("/api/settings/github-token", json={"token": "ghp_x"})
    assert r.status_code == 410 and "GitHub App" in r.json()["detail"]


def test_never_logs_the_token(capsys, monkeypatch):
    from security.legacy_pat import accept_new_tenant_pat
    assert accept_new_tenant_pat("t1", "ghp_secret_value_123", source="test") is False
    out = capsys.readouterr()
    assert "ghp_secret_value_123" not in out.out + out.err


def test_read_path_kept_for_back_compat(monkeypatch):
    import db
    import identity.github_token as gt
    monkeypatch.setattr(db, "get_tenant", lambda tid: {"github_token": "ghp_legacy"})
    assert gt._get_tenant_pat("t1") == "ghp_legacy"
    monkeypatch.setattr(db, "get_tenant", lambda tid: {"github_token": None})
    assert gt._get_tenant_pat("t1") == ""

