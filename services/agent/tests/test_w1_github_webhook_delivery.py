"""W1 small-items #1 - GitHub webhook deliveries must reach the handlers.

Prod evidence (2026-10-20): GITHUB_WEBHOOK_SECRET is unset and only
GITHUB_APP_WEBHOOK_SECRET is set, so /webhook/github rejected every signed
delivery; and /api/github/webhook (the App URL) was 403d by the CSRF
middleware because GitHub sends no Origin/Referer. No DB, no network.
"""
from __future__ import annotations

import hashlib
import hmac

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

import webhooks.github as gh
from security.csrf import CSRFMiddleware
from security.webhook_verify import WebhookVerifyMiddleware, github_webhook_secret

pytestmark = pytest.mark.unit

BODY = b'{"action":"opened"}'


def _sig(secret: str, body: bytes = BODY) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


@pytest.fixture
def no_secrets(monkeypatch):
    for name in ("GITHUB_WEBHOOK_SECRET", "GITHUB_APP_WEBHOOK_SECRET", "SQ_ALLOW_UNSIGNED_WEBHOOKS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(gh, "WEBHOOK_SECRET", "")


def test_app_secret_is_used_when_legacy_secret_unset(no_secrets, monkeypatch):
    monkeypatch.setenv("GITHUB_APP_WEBHOOK_SECRET", "app-secret")
    assert github_webhook_secret() == "app-secret"
    assert gh.verify_signature(BODY, _sig("app-secret")) is True
    assert gh.verify_signature(BODY, _sig("other")) is False
    assert gh.verify_signature(BODY, "") is False


def test_legacy_secret_wins_when_both_set(no_secrets, monkeypatch):
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "legacy")
    monkeypatch.setenv("GITHUB_APP_WEBHOOK_SECRET", "app-secret")
    assert gh.verify_signature(BODY, _sig("legacy")) is True
    assert gh.verify_signature(BODY, _sig("app-secret")) is False


def test_fails_closed_when_neither_secret_set(no_secrets):
    assert github_webhook_secret() == ""
    assert gh.verify_signature(BODY, _sig("")) is False


def test_non_ascii_signature_is_rejected_not_raised(no_secrets, monkeypatch):
    monkeypatch.setenv("GITHUB_APP_WEBHOOK_SECRET", "app-secret")
    assert gh.verify_signature(BODY, "sha256=" + chr(233) * 2) is False


def _app():
    app = FastAPI()

    @app.post("/webhook/github")
    async def wh(request: Request):
        body = await request.body()
        ok = gh.verify_signature(body, request.headers.get("X-Hub-Signature-256", ""))
        return {"ok": ok}

    @app.post("/api/github/webhook")
    async def app_wh():
        return {"ok": True}

    @app.post("/api/other")
    async def other():
        return {"ok": True}

    app.add_middleware(WebhookVerifyMiddleware)
    app.add_middleware(CSRFMiddleware)
    return TestClient(app)


def test_middleware_and_handler_agree_on_legacy_secret(no_secrets, monkeypatch):
    """Signed with GITHUB_WEBHOOK_SECRET while the App secret is also set:
    the middleware must not 401 it for not matching the App secret."""
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "legacy")
    monkeypatch.setenv("GITHUB_APP_WEBHOOK_SECRET", "app-secret")
    r = _app().post("/webhook/github", content=BODY, headers={"X-Hub-Signature-256": _sig("legacy")})
    assert r.status_code == 200 and r.json() == {"ok": True}


def test_middleware_rejects_bad_signature(no_secrets, monkeypatch):
    monkeypatch.setenv("GITHUB_APP_WEBHOOK_SECRET", "app-secret")
    r = _app().post("/webhook/github", content=BODY, headers={"X-Hub-Signature-256": _sig("nope")})
    assert r.status_code == 401


def test_github_app_webhook_is_csrf_exempt():
    """GitHub sends no Origin/Referer; the HMAC in the handler is the gate."""
    client = _app()
    assert client.post("/api/github/webhook", content=BODY).status_code == 200
    # neighbouring paths are still protected
    assert client.post("/api/other", content=BODY).status_code == 403
    assert client.post("/api/github/webhookx", content=BODY).status_code == 403
