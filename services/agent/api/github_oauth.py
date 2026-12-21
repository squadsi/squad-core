"""
github_oauth.py — GitHub OAuth integration for easy user connection

Flow:
1. User clicks "Connect GitHub" button
2. Redirected to GitHub authorization page
3. GitHub redirects back with code
4. We exchange code for access token
5. Token saved to tenant, user is connected
"""

import os
import secrets
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse

router = APIRouter()

# OAuth config
GITHUB_CLIENT_ID = os.getenv("GITHUB_APP_CLIENT_ID", os.getenv("GITHUB_CLIENT_ID", ""))
GITHUB_CLIENT_SECRET = os.getenv("GITHUB_APP_CLIENT_SECRET", os.getenv("GITHUB_CLIENT_SECRET", ""))
APP_URL = os.getenv("APP_URL", "http://localhost:8080")

# Store state tokens temporarily
_oauth_states: dict[str, dict] = {}


def _redirect_uri() -> str:
    return f"{APP_URL}/api/github/callback"


def _portal_url(path: str) -> str:
    return f"{APP_URL}{path}"


@router.get("/api/github/connect")
async def github_connect(request: Request):
    if not GITHUB_CLIENT_ID:
        raise HTTPException(status_code=503, detail="GitHub OAuth not configured.")

    session_token = request.cookies.get("session")
    tenant_id = None
    if session_token:
        try:
            from api.auth import get_session
            session = get_session(session_token)
            tenant_id = session.get("tenant_id") if session else None
        except Exception:
            pass

    if not tenant_id:
        raise HTTPException(status_code=401, detail="Please log in first")

    state = secrets.token_urlsafe(32)
    _oauth_states[state] = {"tenant_id": tenant_id}

    params = {
        "client_id": GITHUB_CLIENT_ID,
        "redirect_uri": _redirect_uri(),
        "scope": "repo read:org",
        "state": state,
    }

    auth_url = f"https://github.com/login/oauth/authorize?{urlencode(params)}"
    return RedirectResponse(url=auth_url)


@router.get("/api/github/callback")
async def github_callback(
    request: Request,
    code: str = None,
    state: str = None,
    error: str = None,
    installation_id: int = None,
    setup_action: str = None,
):
    # With "Request user authorization (OAuth) during installation" enabled
    # on the GitHub App, GitHub skips the Setup URL and sends the install
    # redirect HERE (code + installation_id + setup_action). Hand it to the
    # App binding flow, which verifies the signed install state and checks
    # GET /user/installations for the authorising user.
    if installation_id is not None or setup_action:
        from api.github_app import _bind_installation, _get_caller_identity
        caller = _get_caller_identity(request)
        return await _bind_installation(
            request, caller, installation_id=installation_id,
            setup_action=setup_action, state=state, code=code,
        )

    if error:
        return RedirectResponse(url=_portal_url(f"/integrations?github_error={error}"))

    if not code or not state:
        return RedirectResponse(url=_portal_url("/integrations?github_error=missing_params"))

    state_data = _oauth_states.pop(state, None)
    if not state_data:
        return RedirectResponse(url=_portal_url("/integrations?github_error=invalid_state"))

    tenant_id = state_data["tenant_id"]

    try:
        async with httpx.AsyncClient() as client:
            response = await client.post(
                "https://github.com/login/oauth/access_token",
                data={
                    "client_id": GITHUB_CLIENT_ID,
                    "client_secret": GITHUB_CLIENT_SECRET,
                    "code": code,
                    "redirect_uri": _redirect_uri(),
                },
                headers={"Accept": "application/json"}
            )

            if response.status_code != 200:
                return RedirectResponse(url=_portal_url("/integrations?github_error=token_exchange_failed"))

            data = response.json()

            if "error" in data:
                return RedirectResponse(url=_portal_url(f"/integrations?github_error={data.get('error_description', data['error'])}"))

            access_token = data.get("access_token")
            if not access_token:
                return RedirectResponse(url=_portal_url("/integrations?github_error=no_token"))

            user_response = await client.get(
                "https://api.github.com/user",
                headers={"Authorization": f"token {access_token}", "Accept": "application/json"}
            )

            if user_response.status_code != 200:
                return RedirectResponse(url=_portal_url("/integrations?github_error=user_fetch_failed"))

            user_data = user_response.json()
            username = user_data.get("login", "unknown")

    except Exception as e:
        print(f"[github_oauth] Error: {e}")
        return RedirectResponse(url=_portal_url("/integrations?github_error=exception"))

    # DEPRECATED: a user OAuth token stored as the tenant's github_token is the
    # same legacy PAT class (security/legacy_pat.py) — not stored by default.
    from security.legacy_pat import accept_new_tenant_pat
    if not accept_new_tenant_pat(tenant_id, access_token, source="github_oauth"):
        return RedirectResponse(url=_portal_url("/integrations?github_error=use_github_app"))
    try:
        import db
        db.update_tenant(tenant_id, {
            "github_token": access_token,
            "github_connected": True,
        })
        print(f"[github_oauth] Connected GitHub for tenant {tenant_id}: {username}")

    except Exception as e:
        print(f"[github_oauth] Save error: {e}")
        return RedirectResponse(url=_portal_url("/integrations?github_error=save_failed"))

    return RedirectResponse(url=_portal_url(f"/integrations?github_connected={username}"))


# NOTE: the former GET /api/github/disconnect (state-changing GET, CSRF-able
# via a plain link) was removed. POST /api/github/disconnect in
# api/github_app.py clears the App installations AND this OAuth token.
