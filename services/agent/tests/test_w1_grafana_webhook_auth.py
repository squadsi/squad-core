"""W1 small-items #2 - POST /webhook/grafana/{project_id} requires a shared token.

Before: no auth at all - anyone could POST an alert for any project_id, which
is audit-logged and dispatched to the proactive observability flow.
"""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

pytestmark = pytest.mark.unit

RESOLVED = {"alerts": [{"status": "resolved", "labels": {"alertname": "x"}}]}


@pytest.fixture
def client():
    from api import admin
    app = FastAPI()
    app.post("/webhook/grafana/{project_id}")(admin.grafana_webhook)
    return TestClient(app)


def test_unset_token_rejects_everything(client, monkeypatch):
    monkeypatch.delenv("SQ_GRAFANA_WEBHOOK_TOKEN", raising=False)
    r = client.post("/webhook/grafana/p1", json=RESOLVED, headers={"Authorization": "Bearer anything"})
    assert r.status_code == 401
    assert client.post("/webhook/grafana/p1", json=RESOLVED).status_code == 401


@pytest.mark.parametrize("headers", [
    {},
    {"Authorization": "Bearer wrong"},
    {"Authorization": "Basic Z3JhZmFuYTp0b2s="},
    {"X-Grafana-Token": "wrong"},
    {"Authorization": "Bearer "},
])
def test_missing_or_wrong_token_is_401(client, monkeypatch, headers):
    monkeypatch.setenv("SQ_GRAFANA_WEBHOOK_TOKEN", "tok")
    assert client.post("/webhook/grafana/p1", json=RESOLVED, headers=headers).status_code == 401


@pytest.mark.parametrize("headers", [
    {"Authorization": "Bearer tok"},
    {"authorization": "bearer tok"},
    {"X-Grafana-Token": "tok"},
])
def test_correct_token_reaches_handler(client, monkeypatch, headers):
    monkeypatch.setenv("SQ_GRAFANA_WEBHOOK_TOKEN", "tok")
    r = client.post("/webhook/grafana/p1", json=RESOLVED, headers=headers)
    assert r.status_code == 200
    assert r.json()["ok"] is True


def test_auth_checked_before_body_parsing(client, monkeypatch):
    monkeypatch.setenv("SQ_GRAFANA_WEBHOOK_TOKEN", "tok")
    r = client.post("/webhook/grafana/p1", content=b"not json")
    assert r.status_code == 401


def test_contact_point_provisioning_sends_bearer_from_env():
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[3]
    cfg = (root / "monitoring/grafana/provisioning/alerting/contact-points.yml").read_text()
    assert "authorization_scheme: Bearer" in cfg
    assert "authorization_credentials: ${SQ_GRAFANA_WEBHOOK_TOKEN}" in cfg
    assert "/webhook/grafana/" in cfg
