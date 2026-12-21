"""W1 small-items #5 - /metrics needs a scrape bearer; /ws/missions is gone."""
from __future__ import annotations

import pathlib

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from security.shared_tokens import verify_metrics_token

pytestmark = pytest.mark.unit

AGENT = pathlib.Path(__file__).resolve().parents[1]


@pytest.fixture
def client():
    app = FastAPI()

    @app.get("/metrics")
    async def metrics(request: Request):
        verify_metrics_token(request)
        return {"ok": True}

    return TestClient(app)


def test_metrics_unset_token_is_401(client, monkeypatch):
    monkeypatch.delenv("SQ_METRICS_TOKEN", raising=False)
    assert client.get("/metrics").status_code == 401
    assert client.get("/metrics", headers={"Authorization": "Bearer "}).status_code == 401


@pytest.mark.parametrize("hdr", [{}, {"Authorization": "Bearer nope"}, {"Authorization": "m3trics"},
                                 {"X-Grafana-Token": "m3trics"}])
def test_metrics_wrong_or_missing_token_is_401(client, monkeypatch, hdr):
    monkeypatch.setenv("SQ_METRICS_TOKEN", "m3trics")
    assert client.get("/metrics", headers=hdr).status_code == 401


def test_metrics_right_token_is_200(client, monkeypatch):
    monkeypatch.setenv("SQ_METRICS_TOKEN", "m3trics")
    assert client.get("/metrics", headers={"Authorization": "Bearer m3trics"}).status_code == 200


def test_main_metrics_handler_uses_the_gate():
    src = (AGENT / "main.py").read_text(encoding="utf-8")
    i = src.index('@app.get("/metrics"')
    assert "verify_metrics_token(request)" in src[i:i + 400]


def test_ws_missions_is_removed_everywhere():
    assert '"/ws/missions"' not in (AGENT / "main.py").read_text(encoding="utf-8")
    assert "/ws/missions" not in (AGENT / "admin/static/missions.html").read_text(encoding="utf-8")


def test_prometheus_scrape_config_sends_bearer():
    cfg = (AGENT.parents[1] / "monitoring/prometheus.yml").read_text(encoding="utf-8")
    assert "type: Bearer" in cfg and "credentials_file:" in cfg
