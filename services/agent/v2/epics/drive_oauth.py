"""v2/epics/drive_oauth.py — per-tenant "Connect Google Drive" (OAuth).

The founder's flow (2026-08-12): the CUSTOMER connects their own Google Drive
(like connecting Slack), so Squad can read THEIR folders — including private ones.
That is per-tenant OAuth, not a global API key. This module is the backend of the
connect button:

  consent_url()  → the Google consent screen (drive.readonly, offline) the
                   customer is sent to; state carries the tenant id.
  exchange_code() → callback: auth code → a long-lived refresh_token (+ access).
  store_refresh_token()/connected_tenants() → persist per-tenant in the existing
                   `integrations` table (platform=google_drive, external_key=tenant:<id>).
  token_for_tenant() → refresh_token → a fresh access_token drive.py can use; falls
                   back to a global API-key connection (public folders) if no OAuth.

Squad's Google OAuth app (client id/secret/redirect) is provisioned ONCE by the
founder in Google Cloud Console and read from env — see _oauth_app(). No google-auth
dep: we speak the OAuth token endpoint directly over httpx. Network fns take an
injectable `http` client so they're testable without hitting Google.
"""
from __future__ import annotations

import os
from typing import Any, Optional
from urllib.parse import urlencode

from observability.logging import get_logger

_log = get_logger("squadcode.epics.drive_oauth")

# Read-only is all an Epic ever needs — never request write scope.
SCOPES = "https://www.googleapis.com/auth/drive.readonly"
_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
_TOKEN = "https://oauth2.googleapis.com/token"
_PLATFORM = "google_drive"


def _oauth_app() -> dict:
    """Squad's Google OAuth app credentials (founder provisions once)."""
    return {
        "client_id": (os.getenv("GOOGLE_OAUTH_CLIENT_ID") or "").strip(),
        "client_secret": (os.getenv("GOOGLE_OAUTH_CLIENT_SECRET") or "").strip(),
        "redirect_uri": (os.getenv("GOOGLE_OAUTH_REDIRECT_URI") or "").strip(),
    }


def _ext_key(tenant_id: str) -> str:
    return f"tenant:{tenant_id}"


def consent_url(tenant_id: str, *, app: Optional[dict] = None) -> str:
    """The URL to send the customer to. offline + prompt=consent guarantees a
    refresh_token on first connect. `state` carries the tenant id back to the
    callback. Returns '' if the OAuth app isn't configured."""
    app = app if app is not None else _oauth_app()
    if not (app.get("client_id") and app.get("redirect_uri")):
        _log.warning("drive oauth: GOOGLE_OAUTH_CLIENT_ID/REDIRECT_URI not set")
        return ""
    params = {
        "client_id": app["client_id"],
        "redirect_uri": app["redirect_uri"],
        "response_type": "code",
        "scope": SCOPES,
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "state": tenant_id or "",
    }
    return f"{_AUTH}?{urlencode(params)}"


def exchange_code(code: str, *, app: Optional[dict] = None,
                  http: Any = None) -> dict:
    """Callback step: swap the auth code for tokens. Returns
    {refresh_token, access_token, expires_in} — {} on error (logged)."""
    app = app if app is not None else _oauth_app()
    if not (code and app.get("client_id") and app.get("client_secret")):
        return {}
    return _token_post({
        "code": code,
        "client_id": app["client_id"],
        "client_secret": app["client_secret"],
        "redirect_uri": app.get("redirect_uri", ""),
        "grant_type": "authorization_code",
    }, http=http)


def refresh_access_token(refresh_token: str, *, app: Optional[dict] = None,
                         http: Any = None) -> str:
    """refresh_token → a fresh access_token ('' on error)."""
    app = app if app is not None else _oauth_app()
    if not (refresh_token and app.get("client_id") and app.get("client_secret")):
        return ""
    data = _token_post({
        "refresh_token": refresh_token,
        "client_id": app["client_id"],
        "client_secret": app["client_secret"],
        "grant_type": "refresh_token",
    }, http=http)
    return data.get("access_token", "")


def _token_post(form: dict, *, http: Any = None) -> dict:
    import httpx
    client = http or httpx.Client(timeout=30.0)
    try:
        r = client.post(_TOKEN, data=form)
        if r.status_code != 200:
            _log.warning("drive oauth token endpoint http %s", r.status_code)
            return {}
        return r.json() or {}
    except Exception as e:  # noqa: BLE001
        _log.warning("drive oauth token post failed: %s", type(e).__name__)
        return {}
    finally:
        if http is None:
            client.close()


def store_refresh_token(tenant_id: str, refresh_token: str) -> bool:
    """Persist the customer's Drive connection in the `integrations` table
    (per-tenant). Best-effort; False on error."""
    if not (tenant_id and refresh_token):
        return False
    try:
        from webhooks.integrations import set_integration
        set_integration(platform=_PLATFORM, external_key=_ext_key(tenant_id),
                        project_id=tenant_id, secret=refresh_token,
                        extra={"kind": "oauth"})
        return True
    except Exception as e:  # noqa: BLE001
        _log.warning("drive oauth store failed: %s", type(e).__name__)
        return False


def _stored_refresh_token(tenant_id: str) -> str:
    """The tenant's stored OAuth refresh_token, '' if not connected."""
    try:
        from webhooks.integrations import resolve_project
        _pid, secret = resolve_project(_PLATFORM, _ext_key(tenant_id))
        return secret or ""
    except Exception as e:  # noqa: BLE001
        _log.debug("drive oauth lookup skipped: %s", type(e).__name__)
        return ""


def token_for_tenant(tenant_id: str, *, app: Optional[dict] = None,
                     http: Any = None) -> dict:
    """Resolve usable Drive creds for a tenant → the shape drive.py wants:
      {"token": <access>}   when the tenant has an OAuth connection, else
      {"api_key": <key>}    when a global API-key connection exists (public), else
      {}                    (not connected).
    """
    rt = _stored_refresh_token(tenant_id)
    if rt:
        access = refresh_access_token(rt, app=app, http=http)
        if access:
            return {"token": access}
        _log.warning("drive oauth: refresh failed for tenant %s", tenant_id)
    # fallback: the legacy global API-key connection (public folders only)
    try:
        from webhooks.integrations import resolve_project
        _pid, secret = resolve_project(_PLATFORM, "default")
        if secret:
            return {"api_key": secret}
    except Exception as e:  # noqa: BLE001
        _log.debug("drive api-key fallback skipped: %s", type(e).__name__)
    return {}


__all__ = ["consent_url", "exchange_code", "refresh_access_token",
           "store_refresh_token", "token_for_tenant", "SCOPES"]
