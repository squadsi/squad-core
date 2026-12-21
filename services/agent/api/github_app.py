"""
github_app.py — GitHub App Integration (Vercel-style)

This is how Vercel, Netlify, Railway connect with GitHub:
1. User clicks "Add GitHub Account"
2. Redirected to GitHub App installation page
3. User selects which repos to grant access
4. GitHub redirects back with installation_id
5. App generates installation token to access repos

Setup:
1. Create GitHub App at https://github.com/settings/apps/new
2. Set these permissions:
   - Repository permissions:
     - Contents: Read
     - Metadata: Read
     - Pull requests: Read & Write (if you want PR creation)
   - Subscribe to events: Push, Pull request (optional)
3. Set Callback URL: https://your-domain/api/github/callback
4. Set Setup URL: https://your-domain/api/github/setup (optional)
5. Generate a private key and download it
6. Set environment variables (see below)

Environment variables:
    GITHUB_APP_ID=123456
    GITHUB_APP_CLIENT_ID=Iv1.xxxxxxxxxx
    GITHUB_APP_CLIENT_SECRET=xxxxxxxxxxxxx
    GITHUB_APP_PRIVATE_KEY="-----BEGIN RSA PRIVATE KEY-----\n..."
    GITHUB_APP_WEBHOOK_SECRET=your_webhook_secret (required: /api/github/webhook answers
        503 without it unless github-app-webhook-fail-closed false)
"""

import os
import time
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import quote

import httpx
import jwt
from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

router = APIRouter(prefix="/api/github", tags=["github"])

# ══════════════════════════════════════════════════════════════════════════════
# Configuration
# ══════════════════════════════════════════════════════════════════════════════

GITHUB_APP_ID = os.getenv("GITHUB_APP_ID", "")
GITHUB_APP_CLIENT_ID = os.getenv("GITHUB_APP_CLIENT_ID", "")
GITHUB_APP_CLIENT_SECRET = os.getenv("GITHUB_APP_CLIENT_SECRET", "")
# The slug of YOUR GitHub App (github.com/apps/<slug>). No default: every self-hoster creates
# their own App; /install answers 503 and /api/setup/status lists it as missing until set.
GITHUB_APP_NAME = os.getenv("GITHUB_APP_NAME", "")
GITHUB_APP_WEBHOOK_SECRET = os.getenv("GITHUB_APP_WEBHOOK_SECRET", "")

# Private key — resolved lazily from AWS Secrets Manager (preferred) or a
# legacy env var. Large PEMs as EB env vars blow CloudFormation's 4096-char
# template parameter budget; see identity/github_app_key.py for details.
from identity.github_app_key import get_github_app_private_key
from observability.logging import get_logger

_log = get_logger("squadcode.github_app")

# Strong refs for detached merged-final-state tasks (GC-safe create_task).
_MERGED_FINAL_TASKS: set = set()

# Base URL for redirects
BASE_URL = os.getenv("BASE_URL", "http://localhost:8000")


# ══════════════════════════════════════════════════════════════════════════════
# JWT Token Generation (for GitHub App authentication)
# ══════════════════════════════════════════════════════════════════════════════

def generate_app_jwt() -> str:
    """
    Generate a JWT signed with the app's private key.
    Used to authenticate as the GitHub App itself.
    """
    private_key = get_github_app_private_key()
    if not private_key or not GITHUB_APP_ID:
        raise HTTPException(status_code=503, detail="GitHub App not configured")

    now = int(time.time())
    payload = {
        "iat": now - 60,  # Issued 60 seconds ago (clock drift)
        "exp": now + (10 * 60),  # Expires in 10 minutes
        "iss": GITHUB_APP_ID,
    }

    return jwt.encode(payload, private_key, algorithm="RS256")


# ── Token cache — reuse installation tokens until near expiry ──────────
import asyncio as _asyncio

_token_cache: dict[int, tuple[str, float]] = {}  # {installation_id: (token, expires_at)}
# ── 2026-05-18 (Phase G: G13) ──
# Pre-fix: 300s (5 min) buffer. Between cache-check and the actual
# httpx request, several seconds can elapse; at 55m59s the cache says
# "good for 1 more second" but the API call uses an expired token.
# Doubling the buffer to 10 min trades a tiny bit of extra token
# refresh churn for much safer headroom against burst-traffic scheduling
# delays.
_TOKEN_REFRESH_BUFFER = 600  # Refresh 10 minutes before expiry

# ── 2026-05-18 (Phase D: D9) ──
# Per-installation asyncio.Lock to serialize cache misses. Pre-fix:
# eight todos all starting at cache-expiry minute 56 would all miss
# the cache simultaneously and each call `/installations/<id>/access_tokens`.
# GitHub's installation-token-create endpoint has tighter rate limits
# than the regular API; under burst it returns 429. With the lock,
# the first concurrent caller fills the cache and the rest read it.
#
# 2026-10-29: ONE LOCK PER (event loop, installation). An asyncio.Lock binds
# to the first loop that waits on it, and the worker runs this coroutine on
# several loops (the ARQ loop + asyncio.run() in executor threads). After the
# 2026-10-28 memory-thrash restarts a waiter from another loop was left on
# the shared Acme lock: every later contended fetch raised "<Lock> is
# bound to a different event loop" (1685x in 4 h) — all of that tenant's
# steps failed preflight ("GitHub connection is temporarily unavailable")
# until the worker restarted. Per-loop locks still serialize the misses of
# one loop; a dead loop's lock is dropped with the loop (weak keys).
import weakref as _weakref  # noqa: E402

_token_locks: "_weakref.WeakKeyDictionary[_asyncio.AbstractEventLoop, dict[int, _asyncio.Lock]]" = \
    _weakref.WeakKeyDictionary()
_token_locks_init = __import__("threading").Lock()


def _get_token_lock(installation_id: int) -> _asyncio.Lock:
    """Lazy-init an asyncio.Lock per (running loop, installation_id).
    Module-level threading lock makes the insert race-safe; the asyncio.Lock
    itself serializes concurrent miss-fillers of that loop."""
    loop = _asyncio.get_running_loop()
    with _token_locks_init:
        per_loop = _token_locks.get(loop)
        if per_loop is None:
            per_loop = {}
            _token_locks[loop] = per_loop
        return per_loop.setdefault(installation_id, _asyncio.Lock())


class GitHubAPIError(Exception):
    """Raised by `get_installation_token` (the internal-caller variant)
    when GitHub returns a non-201 response. Carries `status_code` so
    callers can distinguish 401 (token rejected) from 5xx (transient).

    Phase D: D10 — pre-fix the function raised `HTTPException` directly,
    which propagated FastAPI semantics into non-HTTP callers (the
    cost meter, claude_runner, push_replayer). Those callers caught
    `Exception` broadly and lost the status_code distinction, mis-
    classifying transient 5xx as permanent.
    """
    def __init__(self, status_code: int, detail: str):
        self.status_code = status_code
        self.detail = detail
        super().__init__(f"GitHub API {status_code}: {detail[:200]}")


async def get_installation_token_with_expiry(installation_id: int) -> tuple[str, float]:
    """Same as `get_installation_token` but returns `(token, expires_at)`.

    Callers that maintain their own cache (e.g. identity/github_token.py)
    MUST use this variant — caching just the token string and applying
    an independent wall-clock TTL produces the 2026-06-07 13:14:38 UTC
    failure mode: the upper cache held a token past its actual 1-hour
    GitHub-side expiry because the upper cache's TTL was anchored to
    when the upper cache wrote it, not to GitHub's `expires_at`.

    Always trust the `expires_at` from this function; subtract a safety
    buffer before treating it as fresh.
    """
    token = await get_installation_token(installation_id)
    cached = _token_cache.get(installation_id)
    if cached:
        return cached  # (token, expires_at)
    # Defensive: should never happen — get_installation_token always
    # populates the cache before returning. Synthesize a conservative
    # expiry so a missing cache doesn't crash the caller.
    return (token, time.time() + 600)


async def get_installation_token(installation_id: int) -> str:
    """Get an installation access token for a specific installation.
    Cached — reuses the same token until 10 minutes before expiry.
    Installation tokens last 1 hour.

    Raises `GitHubAPIError` on failure (NOT HTTPException — see
    `get_installation_token_or_raise` for the HTTP-friendly wrapper
    used by FastAPI route handlers).

    Concurrency: cache misses are serialized per installation_id via
    `_get_token_lock` so concurrent calls don't all hit GitHub's
    installation-token-create endpoint at once.

    Callers that maintain their own cache MUST call
    `get_installation_token_with_expiry` instead — applying a wall-clock
    TTL to the bare token string causes stale-token failures past the
    real 1-hour expiry (see 2026-06-07 13:14:38 UTC incident).
    """
    import time as _time

    # Fast path: cache hit, no lock needed.
    cached = _token_cache.get(installation_id)
    if cached:
        token, expires_at = cached
        if _time.time() < expires_at - _TOKEN_REFRESH_BUFFER:
            return token

    # Slow path: serialized cache miss.
    async with _get_token_lock(installation_id):
        # Re-check under lock — another waiter may have filled the cache.
        cached = _token_cache.get(installation_id)
        if cached:
            token, expires_at = cached
            if _time.time() < expires_at - _TOKEN_REFRESH_BUFFER:
                return token

        # Generate fresh token
        app_jwt = generate_app_jwt()

        async with httpx.AsyncClient() as client:
            response = await client.post(
                f"https://api.github.com/app/installations/{installation_id}/access_tokens",
                headers={
                    "Authorization": f"Bearer {app_jwt}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                }
            )

            if response.status_code != 201:
                raise GitHubAPIError(
                    status_code=response.status_code,
                    detail=f"Failed to get installation token: {response.text}",
                )

            data = response.json()
            token = data["token"]

            # Parse expiry — GitHub returns "expires_at": "2024-01-01T00:00:00Z"
            expires_at = _time.time() + 3600  # Default 1 hour
            if data.get("expires_at"):
                try:
                    from datetime import datetime
                    dt = datetime.fromisoformat(data["expires_at"].replace("Z", "+00:00"))
                    expires_at = dt.timestamp()
                except Exception:
                    pass

            # Cache it
            _token_cache[installation_id] = (token, expires_at)
            from v2.contracts.app_permissions import remember as _remember_perms  # noqa: PLC0415
            _remember_perms(installation_id, data.get("permissions"), token)
            print(f"[github_app] Cached token for installation {installation_id} (expires in {int(expires_at - _time.time())}s)", flush=True)

            return token


async def get_installation_token_or_raise(installation_id: int) -> str:
    """FastAPI-friendly wrapper around `get_installation_token` —
    converts internal `GitHubAPIError` to `HTTPException` so route
    handlers can let it propagate to the response.

    Phase D: D10 — non-HTTP callers (claude_runner, push_replayer,
    cost meter) use `get_installation_token` directly and catch
    `GitHubAPIError` cleanly; FastAPI route handlers use this wrapper.
    """
    try:
        return await get_installation_token(installation_id)
    except GitHubAPIError as e:
        raise HTTPException(status_code=e.status_code, detail=e.detail) from e


# ══════════════════════════════════════════════════════════════════════════════
# Installation Flow (Vercel-style)
# ══════════════════════════════════════════════════════════════════════════════

def _safe_redirect(candidate: Optional[str]) -> str:
    """Post-install landing path. Relative paths only — no scheme, no
    protocol-relative ("//host") or backslash tricks (open redirect)."""
    value = (candidate or "").strip()
    if not value.startswith("/") or value.startswith("//") or "\\" in value or "onboarding" in value:
        return _DEFAULT_LANDING
    return value.split("?", 1)[0].split("#", 1)[0] or _DEFAULT_LANDING


# squad-core: the connect flow lands on the Admin UI's Setup page (the hosted product's /integrations and
# /onboarding pages do not exist here); every landing is absolute on the Admin UI (branding.admin_url).
_DEFAULT_LANDING = "/setup"


def _landing(path: str) -> str:
    return __import__("branding").admin_url() + _safe_redirect(path)


@router.get("/install")
async def install_app(request: Request, redirect: str = None):
    """
    Redirect user to GitHub App installation page.
    User will select which repos to grant access to.

    Mints a signed, single-use, 15-minute state bound to the caller's
    (tenant_id, user_id); /setup refuses to bind without it.
    """
    if not GITHUB_APP_NAME:
        raise HTTPException(status_code=503, detail="GitHub App not configured")

    caller = _get_caller_identity(request)
    if not caller:
        raise HTTPException(status_code=401, detail="Please log in first")

    redirect_url = _safe_redirect(redirect or request.headers.get("referer", _DEFAULT_LANDING))

    from security.github_install_state import InstallStateError, mint_state
    try:
        state = mint_state(caller["tenant_id"], caller["user_id"], redirect_url)
    except InstallStateError as e:
        raise HTTPException(status_code=e.status, detail=e.detail) from e

    install_url = (
        f"https://github.com/apps/{GITHUB_APP_NAME}/installations/new?state={quote(state, safe='')}"
    )
    return RedirectResponse(url=install_url)


@router.get("/setup")
async def setup_callback(
    request: Request,
    installation_id: int = None,
    setup_action: str = None,
    state: str = None,
    code: str = None,
):
    """
    GitHub redirects here after app installation.
    This is the "Setup URL" configured in your GitHub App.

    installation_id is attacker-controllable query data. Binding requires
    the caller's session AND the signed state minted by /install for that
    same tenant+user AND proof that the installation is the caller's (see
    _bind_installation).
    """
    caller = _get_caller_identity(request)
    return await _bind_installation(
        request, caller, installation_id=installation_id,
        setup_action=setup_action, state=state, code=code,
    )


# ── Installation binding (shared by /api/github/setup and the OAuth
#    callback when "Request user authorization during installation" is on) ──

# Clock skew tolerated between our state's iat and GitHub's created_at.
_FRESH_INSTALL_SKEW_S = 120


def _setup_error(redirect_base: str, code: str, status: int, message: str) -> HTMLResponse:
    """Browser-facing failure: real HTTP status (so it is auditable and
    testable) plus a short page that bounces back to the portal."""
    import html as _html
    target = f"{_landing(redirect_base)}?github_error={quote(code, safe='')}"
    t = _html.escape(target, quote=True)
    body = (
        "<!doctype html><html><head><meta charset='utf-8'>"
        f"<meta http-equiv='refresh' content='5;url={t}'>"
        "<title>GitHub connection failed</title></head><body>"
        f"<p>{_html.escape(message)}</p><p><a href='{t}'>Back to squad-core</a></p>"
        "</body></html>"
    )
    return HTMLResponse(body, status_code=status)


def _is_super_admin(request: Request) -> bool:
    try:
        from api.admin import verify_super_admin
        verify_super_admin(request, request.headers.get("x-admin-token"))
        return True
    except HTTPException:
        _log.debug("github_app.caller_not_super_admin")
        return False
    except Exception as e:
        _log.warning("github_app.super_admin_check_failed", error=str(e)[:200])
        return False


async def _fetch_installation(installation_id: int) -> dict:
    """GET /app/installations/{id} as the App. Raises GitHubAPIError."""
    app_jwt = generate_app_jwt()
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.get(
            f"https://api.github.com/app/installations/{int(installation_id)}",
            headers={
                "Authorization": f"Bearer {app_jwt}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
    if response.status_code != 200:
        raise GitHubAPIError(response.status_code, response.text[:300])
    return response.json()


async def _user_can_access_installation(code: str, installation_id: int) -> tuple[bool, str]:
    """GitHub's documented user-to-server check: exchange the OAuth code
    (present when the App has "Request user authorization (OAuth) during
    installation" enabled) and confirm installation_id is listed by
    GET /user/installations for that GitHub user. The user token is used
    once and never stored."""
    if not (GITHUB_APP_CLIENT_ID and GITHUB_APP_CLIENT_SECRET):
        return False, "oauth_not_configured"
    target = int(installation_id)
    async with httpx.AsyncClient(timeout=15) as client:
        tok_resp = await client.post(
            "https://github.com/login/oauth/access_token",
            data={
                "client_id": GITHUB_APP_CLIENT_ID,
                "client_secret": GITHUB_APP_CLIENT_SECRET,
                "code": code,
            },
            headers={"Accept": "application/json"},
        )
        try:
            tok_data = tok_resp.json() if tok_resp.status_code == 200 else {}
        except Exception as e:
            _log.warning("github_app.oauth_code_exchange_bad_json", error=str(e)[:200])
            tok_data = {}
        user_token = tok_data.get("access_token") if isinstance(tok_data, dict) else None
        if not user_token:
            return False, "code_exchange_failed"
        for page in range(1, 11):  # 1000 installations is plenty for one user
            resp = await client.get(
                "https://api.github.com/user/installations",
                params={"per_page": 100, "page": page},
                headers={
                    "Authorization": f"Bearer {user_token}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
            )
            if resp.status_code != 200:
                return False, "user_installations_failed"
            items = (resp.json() or {}).get("installations") or []
            if any(int((i or {}).get("id") or 0) == target for i in items):
                return True, "ok"
            if len(items) < 100:
                break
    return False, "not_in_user_installations"


def _created_after(installation: dict, issued_at: int) -> bool:
    """True when GitHub created this installation after the caller started
    the flow (minus clock skew) — i.e. it is the one they just installed."""
    raw = (installation or {}).get("created_at")
    if not raw:
        return False
    try:
        if isinstance(raw, (int, float)):
            created = float(raw)
        else:
            created = datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp()
    except Exception as e:
        _log.warning("github_app.installation_created_at_unparseable", value=str(raw)[:64], error=str(e)[:200])
        return False
    return created >= int(issued_at) - _FRESH_INSTALL_SKEW_S


def _stored_login(tenant_id: str, installation_id: int) -> str:
    for inst in _get_installations(tenant_id):
        if isinstance(inst, dict) and _same_installation(inst.get("installation_id"), installation_id):
            return inst.get("account_login") or _installation_account_login(inst) or "unknown"
    return "unknown"


async def _bind_installation(
    request: Request,
    caller: Optional[dict],
    installation_id: Optional[int],
    setup_action: Optional[str] = None,
    state: Optional[str] = None,
    code: Optional[str] = None,
):
    """Attach installation_id to the caller's tenant — only when we can tie
    it to the caller. Checks, in order:

    1. logged-in session (tenant + user) — else 401;
    2. already bound to this tenant -> no-op success (GitHub's "configure"
       page redirects with setup_action=update and no state);
    3. signed state minted by /install for this exact tenant+user, unexpired,
       nonce not yet used — else 400 (missing/expired/reused) / 403
       (forged/mismatched);
    4. not bound to a DIFFERENT tenant — else 409 (super-admin may move it);
    5. ownership proof:
       a. code present (OAuth-on-install enabled): /user/installations of
          the authorising GitHub user must list installation_id — else 403;
       b. no code: the installation must have been created by GitHub after
          this state was issued (the install the user just did) — else 403.
    """
    from security.github_install_state import (
        InstallStateError,
        consume_nonce,
        peek_state,
        verify_state,
    )

    peeked = peek_state(state) or {}
    redirect_base = _safe_redirect(peeked.get("r") or _DEFAULT_LANDING)

    if not caller or not caller.get("tenant_id"):
        return _setup_error(redirect_base, "no_session", 401,
                            "Please log in to squad-core, then connect GitHub again.")

    if not installation_id:
        reason = "pending_approval" if setup_action == "request" else "no_installation"
        return RedirectResponse(url=f"{_landing(redirect_base)}?github_error={reason}")

    tenant_id = caller["tenant_id"]
    installation_id = int(installation_id)
    current_owner = _find_tenant_by_installation(installation_id)

    if current_owner == tenant_id:
        login = _stored_login(tenant_id, installation_id)
        return RedirectResponse(url=f"{_landing(redirect_base)}?github_connected={quote(login, safe='')}")

    try:
        payload = verify_state(state, tenant_id=tenant_id, user_id=caller.get("user_id") or "")
    except InstallStateError as e:
        _log.warning("github_app.setup_refused", tenant_id=tenant_id,
                     installation_id=installation_id, reason=e.code)
        return _setup_error(redirect_base, e.code, e.status,
                            "This GitHub connection link is invalid or has expired. "
                            "Start again from squad-core -> Setup -> GitHub (or: python -m tools.first_run github-install).")
    if not consume_nonce(payload["n"]):
        _log.warning("github_app.setup_state_replay", tenant_id=tenant_id,
                     installation_id=installation_id)
        return _setup_error(redirect_base, "state_reused", 400,
                            "This GitHub connection link was already used. Start again.")

    is_super = _is_super_admin(request)
    if current_owner and current_owner != tenant_id and not is_super:
        _log.warning("github_app.setup_installation_bound_elsewhere", tenant_id=tenant_id,
                     installation_id=installation_id, owner_tenant_id=current_owner)
        return _setup_error(redirect_base, "installation_already_linked", 409,
                            "This GitHub installation is already connected to another "
                            "squad-core workspace.")

    try:
        installation = await _fetch_installation(installation_id)
    except GitHubAPIError as e:
        if e.status_code == 404:
            return _setup_error(redirect_base, "installation_not_found", 400,
                                "GitHub does not know this installation.")
        _log.warning("github_app.setup_lookup_failed", installation_id=installation_id,
                     status=e.status_code)
        return _setup_error(redirect_base, "setup_failed", 502, "Could not reach GitHub.")
    except HTTPException as e:
        _log.warning("github_app.setup_not_configured", status=e.status_code)
        return _setup_error(redirect_base, "setup_failed", e.status_code, str(e.detail))
    except Exception as e:
        _log.warning("github_app.setup_error", installation_id=installation_id, error=str(e)[:200])
        return _setup_error(redirect_base, "setup_failed", 502, "Could not reach GitHub.")

    if code:
        ok, why = await _user_can_access_installation(code, installation_id)
        if not ok:
            _log.warning("github_app.setup_user_check_failed", tenant_id=tenant_id,
                         installation_id=installation_id, reason=why)
            return _setup_error(redirect_base, "installation_not_accessible", 403,
                                "Your GitHub account does not have access to this installation.")
        proof = "user_installations"
    elif _created_after(installation, payload.get("iat") or 0):
        proof = "fresh_install"
    else:
        _log.warning("github_app.setup_ownership_unverified", tenant_id=tenant_id,
                     installation_id=installation_id, detail="pre-existing installation, no OAuth code")
        return _setup_error(redirect_base, "ownership_unverified", 403,
                            "squad-core could not confirm this GitHub installation is yours. "
                            "If the app was installed before, uninstall it on GitHub and "
                            "connect again from squad-core (or bind it with: python -m tools.first_run github-install).")

    account = installation.get("account") or {}
    account_login = account.get("login", "unknown")
    account_type = account.get("type", "User")  # "User" or "Organization"

    if current_owner and current_owner != tenant_id:  # super-admin move
        _remove_installation(current_owner, installation_id)
        _log.warning("github_app.installation_moved_by_super_admin",
                     installation_id=installation_id, from_tenant_id=current_owner, to_tenant_id=tenant_id)

    _save_installation(tenant_id, {
        "installation_id": installation_id,
        "account_login": account_login,
        "account_type": account_type,
        "installed_at": datetime.now(timezone.utc).isoformat(),
    })
    _log.info("github_app.installation_bound", installation_id=installation_id,
              account_login=account_login, tenant_id=tenant_id, user_id=caller.get("user_id"), proof=proof)

    return RedirectResponse(
        url=f"{_landing(redirect_base)}?github_connected={quote(account_login, safe='')}&type={account_type.lower()}"
    )


@router.get("/callback")
async def oauth_callback(
    request: Request,
    code: str = None,
    state: str = None,
    error: str = None,
):
    """
    OAuth callback for user authorization.
    Used when you need user-level access (optional).
    """
    if error:
        return RedirectResponse(url=f"{_landing(_DEFAULT_LANDING)}?github_error={quote(str(error), safe='')}")

    if not code:
        return RedirectResponse(url=f"{_landing(_DEFAULT_LANDING)}?github_error=no_code")

    # Exchange code for user token (if needed for user identity)
    try:
        async with httpx.AsyncClient() as client:
            response = await client.post(
                "https://github.com/login/oauth/access_token",
                data={
                    "client_id": GITHUB_APP_CLIENT_ID,
                    "client_secret": GITHUB_APP_CLIENT_SECRET,
                    "code": code,
                },
                headers={"Accept": "application/json"}
            )

            data = response.json()
            if "error" in data:
                return RedirectResponse(url=f"{_landing(_DEFAULT_LANDING)}?github_error={quote(str(data['error']), safe='')}")

            # We don't usually need the user token for GitHub Apps
            # The installation token is what we use to access repos

    except Exception as e:
        print(f"[github_app] OAuth error: {e}")

    return RedirectResponse(url=f"{_landing(_DEFAULT_LANDING)}?github_connected=true")


# ══════════════════════════════════════════════════════════════════════════════
# API Endpoints
# ══════════════════════════════════════════════════════════════════════════════

@router.get("/status")
async def github_status(request: Request):
    """Check GitHub App connection status for current tenant (supports multiple installations)."""
    tenant_id = _get_tenant_from_session(request)
    if not tenant_id:
        return {"connected": False, "reason": "Not logged in"}

    installations = _get_installations(tenant_id)
    if not installations:
        return {"connected": False, "reason": "GitHub not connected"}

    # Aggregate repos from all installations
    all_repos = []
    accounts = []
    errors = []

    for installation in installations:
        try:
            token = await get_installation_token(installation["installation_id"])

            async with httpx.AsyncClient() as client:
                response = await client.get(
                    "https://api.github.com/installation/repositories?per_page=100",
                    headers={
                        "Authorization": f"token {token}",
                        "Accept": "application/vnd.github+json",
                    }
                )

                if response.status_code == 200:
                    data = response.json()
                    repos = [
                        {
                            "full_name": r["full_name"],
                            "private": r["private"],
                            "default_branch": r.get("default_branch", "main"),
                            "owner": r["owner"]["login"],
                        }
                        for r in data.get("repositories", [])
                    ]
                    all_repos.extend(repos)

                    accounts.append({
                        "account": installation["account_login"],
                        "account_type": installation.get("account_type", "User"),
                        "installation_id": installation["installation_id"],
                        "repos_count": len(repos),
                        "installed_at": installation.get("installed_at"),
                    })

        except Exception as e:
            print(f"[github_app] Status check error for {installation.get('account_login')}: {e}")
            errors.append({
                "account": installation.get("account_login"),
                "error": str(e)[:100],
            })

    if not accounts and errors:
        return {
            "connected": False,
            "reason": "All installations invalid",
            "errors": errors,
        }

    return {
        "connected": True,
        "accounts": accounts,
        "account": accounts[0]["account"] if accounts else None,  # Primary for backward compat
        "repos_count": len(all_repos),
        "repos": all_repos,
        "errors": errors if errors else None,
    }


@router.get("/repos")
async def list_repos(request: Request):
    """List all repos the app has access to."""
    tenant_id = _get_tenant_from_session(request)
    if not tenant_id:
        raise HTTPException(status_code=401, detail="Not logged in")

    installation = _get_installation(tenant_id)
    if not installation:
        raise HTTPException(status_code=400, detail="GitHub not connected")

    try:
        token = await get_installation_token(installation["installation_id"])

        async with httpx.AsyncClient() as client:
            response = await client.get(
                "https://api.github.com/installation/repositories?per_page=100",
                headers={
                    "Authorization": f"token {token}",
                    "Accept": "application/vnd.github+json",
                }
            )

            if response.status_code != 200:
                raise HTTPException(status_code=response.status_code, detail="Failed to fetch repos")

            data = response.json()
            return {
                "total_count": data.get("total_count", 0),
                "repositories": [
                    {
                        "id": r["id"],
                        "full_name": r["full_name"],
                        "name": r["name"],
                        "owner": r["owner"]["login"],
                        "private": r["private"],
                        "default_branch": r.get("default_branch", "main"),
                        "description": r.get("description", ""),
                        "language": r.get("language"),
                        "updated_at": r.get("updated_at"),
                    }
                    for r in data.get("repositories", [])
                ]
            }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.api_route("/disconnect", methods=["POST", "DELETE"])
async def disconnect(request: Request, installation_id: int = None):
    """Remove GitHub connection for the caller's tenant.

    POST (or DELETE) only — a state-changing GET was CSRF-able through a
    plain link/img tag (SameSite=Lax still sends the cookie on top-level
    GETs); GET now answers 405. With installation_id: removes that one
    installation, 404 unless it belongs to the caller's tenant. Without:
    removes every installation and the legacy OAuth/PAT token (this also
    replaces the old GET /api/github/disconnect in api/github_oauth.py).
    """
    tenant_id = _get_tenant_from_session(request)
    if not tenant_id:
        raise HTTPException(status_code=401, detail="Not logged in")

    if installation_id is not None:
        owned = any(
            isinstance(i, dict) and _same_installation(i.get("installation_id"), installation_id)
            for i in _get_installations(tenant_id)
        )
        if not owned:
            raise HTTPException(status_code=404, detail="Installation not found for this workspace")
        _token_cache.pop(int(installation_id), None)
    else:
        for inst in _get_installations(tenant_id):
            if isinstance(inst, dict) and str(inst.get("installation_id") or "").isdigit():
                _token_cache.pop(int(inst["installation_id"]), None)

    _remove_installation(tenant_id, installation_id)
    return {"ok": True, "message": "GitHub disconnected"}


@router.get("/token")
async def get_token_for_indexing(request: Request):
    """
    Get installation token for repo indexing.
    Internal use only - used by the indexer.
    """
    tenant_id = _get_tenant_from_session(request)
    if not tenant_id:
        raise HTTPException(status_code=401, detail="Not logged in")

    installation = _get_installation(tenant_id)
    if not installation:
        raise HTTPException(status_code=400, detail="GitHub not connected")

    try:
        token = await get_installation_token(installation["installation_id"])
        return {"token": token, "expires_in": 3600}  # Installation tokens expire in 1 hour
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ══════════════════════════════════════════════════════════════════════════════
# Health / observability — installation token cache snapshot
# ══════════════════════════════════════════════════════════════════════════════

@router.get("/installations/health")
async def installations_health(request: Request):
    """Operator view of the installation-token cache.

    Returns the current in-memory state of `_token_cache` — for each
    installation_id we know about, the token's GitHub-side expiry, the
    age of the cached entry, and the wall-clock time until forced
    refresh fires. Lets operators see at a glance whether the cache is
    about to expire (or already has) BEFORE a customer spec runs into
    "Invalid username or token".

    Built in response to the 2026-06-07 13:14:38 UTC Acme
    incident: a stale upper cache held a token past the lower cache's
    real expiry. The bug is fixed (see identity/github_token.py
    `_CACHE_EXPIRY_SAFETY_BUFFER`), but exposing the cache state lets
    the next class of bug surface in seconds instead of hours.

    Includes the per-owner auth-failure recurrence map from
    workspace/local_repo.py so operators can see which owners have had
    recent auth failures (and therefore have the tightened 5-min stale
    tolerance currently active).

    Gated on admin token. NEVER returns the token VALUES — only ages
    and metadata. Token leakage via this endpoint would be worse than
    the bug it's meant to surface.
    """
    # Admin check — same pattern as other ops endpoints.
    from api.admin import verify_super_admin
    verify_super_admin(request, request.headers.get("x-admin-token"))

    import time as _time
    now = _time.time()

    rows = []
    for installation_id, cached in sorted(_token_cache.items()):
        token, expires_at = cached
        rows.append({
            "installation_id": installation_id,
            "token_age_seconds": int(now - (expires_at - 3600)),  # mint time ≈ expires_at - 1h
            "expires_in_seconds": int(expires_at - now),
            "refresh_due_in_seconds": int(
                expires_at - now - _TOKEN_REFRESH_BUFFER
            ),
            "is_past_real_expiry": now >= expires_at,
            "is_past_refresh_buffer": now >= (expires_at - _TOKEN_REFRESH_BUFFER),
        })

    # Per-owner auth-failure recurrence map (from local_repo). Lets
    # operators see which owners are currently in "degraded stale
    # tolerance" mode (5 min instead of 30).
    try:
        from workspace.local_repo import (
            _AUTH_FAIL_LAST_SEEN,
            _AUTH_FAIL_RECURRENCE_WINDOW_S,
            _STALE_TOLERANCE_DEGRADED_S,
            _STALE_TOLERANCE_S,
        )
        auth_failures = []
        for owner, last_ts in sorted(_AUTH_FAIL_LAST_SEEN.items()):
            age = now - last_ts
            auth_failures.append({
                "owner": owner,
                "last_failure_seconds_ago": int(age),
                "within_recurrence_window": age <= _AUTH_FAIL_RECURRENCE_WINDOW_S,
                "active_stale_tolerance_seconds": (
                    _STALE_TOLERANCE_DEGRADED_S
                    if age <= _AUTH_FAIL_RECURRENCE_WINDOW_S
                    else _STALE_TOLERANCE_S
                ),
            })
    except Exception as _e:
        # Don't fail the health probe if local_repo's internals shift.
        auth_failures = []

    return {
        "ok": True,
        "now_unix": int(now),
        "installations": rows,
        "installation_count": len(rows),
        "refresh_buffer_seconds": _TOKEN_REFRESH_BUFFER,
        "recent_auth_failures_by_owner": auth_failures,
    }


# ══════════════════════════════════════════════════════════════════════════════
# Webhook Handler (for real-time updates)
# ══════════════════════════════════════════════════════════════════════════════

@router.post("/webhook")
async def webhook_handler(
    request: Request,
    x_github_event: str = Header(None),
    x_hub_signature_256: str = Header(None),
):
    """
    Handle GitHub webhooks.
    Configure this URL in your GitHub App settings.
    """
    body = await request.body()

    # Verify webhook signature. Secret read per request (rotations / tests).
    secret = os.getenv("GITHUB_APP_WEBHOOK_SECRET", "") or GITHUB_APP_WEBHOOK_SECRET
    signed = False
    if secret:
        import hashlib
        import hmac

        expected_signature = "sha256=" + hmac.new(
            secret.encode(),
            body,
            hashlib.sha256
        ).hexdigest()

        if not hmac.compare_digest(expected_signature, x_hub_signature_256 or ""):
            raise HTTPException(status_code=401, detail="Invalid signature")
        signed = True
    else:
        # Default ON since W1 small-items: prod sets GITHUB_APP_WEBHOOK_SECRET
        # (verified SET 2026-10-20), so an unset secret is a misconfiguration.
        _log.error("github_app.webhook_rejected_no_secret",
                   detail="GITHUB_APP_WEBHOOK_SECRET unset: unsigned deliveries are refused")
        raise HTTPException(status_code=503, detail="Webhook secret not configured")

    try:
        import json as _json
        payload = _json.loads(body or b"{}")
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON") from None
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid payload")
    action = payload.get("action", "")

    print(f"[github_app] Webhook: {x_github_event} - {action}")

    # Handle different events
    if x_github_event == "installation":
        # App was installed or uninstalled
        installation_id = payload.get("installation", {}).get("id")
        if action in ("deleted", "suspend"):
            # Customer uninstalled/suspended the App. Two cleanup steps
            # required, both previously missing (silent-failure footgun
            # uncovered 2026-05-18):
            #   1. Drop the cached installation token. GitHub revoked
            #      it the moment they processed the uninstall; any
            #      cached copy still in `_token_cache` is dead, and
            #      sending it produces "Invalid username or token" on
            #      every clone/push for up to 55 minutes.
            #   2. Remove the installation row from `tenants[id]`'s
            #      `github_app` array. Without this, the dashboard
            #      still says "GitHub connected" and every spec keeps
            #      failing for the same reason.
            try:
                _token_cache.pop(int(installation_id), None)
            except Exception:
                pass
            try:
                # Phase D: D4 — single inverse map. Prior inline loop
                # had two slightly different shapes across call sites,
                # easy to drift. The helper unifies the lookup so
                # `installation_id → tenant_id` is one place.
                _tid_to_remove = _find_tenant_by_installation(installation_id)
                if _tid_to_remove and not signed and not await _confirm_installation_event(
                    installation_id, action
                ):
                    _log.error("github_app.webhook_unsigned_unbind_unconfirmed",
                               installation_id=installation_id, action=action)
                    _tid_to_remove = None
                if _tid_to_remove:
                    _remove_installation(_tid_to_remove, installation_id=installation_id)
                    print(
                        f"[github_app] Removed installation {installation_id} "
                        f"from tenant {_tid_to_remove} ({action})",
                        flush=True,
                    )
            except Exception as _rm_err:
                print(
                    f"[github_app] Could not remove installation "
                    f"{installation_id} from tenants: {_rm_err}",
                    flush=True,
                )
            print(f"[github_app] Installation {installation_id} {action}")
        elif action == "unsuspend":
            # Re-enabled. Cache should be empty (was invalidated on
            # suspend); next call regenerates a fresh token.
            try:
                _token_cache.pop(int(installation_id), None)
            except Exception:
                pass
            print(f"[github_app] Installation {installation_id} unsuspended")

    elif x_github_event == "installation_repositories":
        # Customer changed which repos the App can access. We don't
        # store a per-repo allowlist (we ask GitHub each call), but the
        # installation TOKEN needs invalidation so the next API request
        # picks up the new scope. Without this, in-flight specs keep
        # trying repos the App was just un-selected from for up to
        # 55 minutes.
        installation_id = payload.get("installation", {}).get("id")
        try:
            _token_cache.pop(int(installation_id), None)
        except Exception:
            pass
        added = len(payload.get("repositories_added", []) or [])
        removed = len(payload.get("repositories_removed", []) or [])
        print(
            f"[github_app] Installation {installation_id} repos changed "
            f"(+{added}/-{removed}) — token cache invalidated"
        )
        # Projects Phase 5: a NEW project may be waiting for exactly this repo
        # (the customer created it / gave the App access). Signed only.
        if action == "added" and added and signed:
            _schedule_greenfield(installation_id, payload.get("repositories_added") or [])

    elif x_github_event == "repository" and action == "created":
        # Selection 'all' installations: a repo created in the account.
        installation_id = (payload.get("installation") or {}).get("id")
        _r = payload.get("repository") or {}
        if installation_id and signed and _r.get("full_name"):
            _schedule_greenfield(installation_id, [_r])

    elif x_github_event == "push":
        # Code was pushed - could trigger re-indexing
        repo = payload.get("repository", {}).get("full_name")
        print(f"[github_app] Push to {repo}")

    elif x_github_event == "pull_request":
        # PR opened/closed - could trigger review
        repo = payload.get("repository", {}).get("full_name")
        pr_number = payload.get("number")
        print(f"[github_app] PR #{pr_number} {action} in {repo}")
        if action in ("opened", "reopened", "ready_for_review", "synchronize"):
            # 2026-10-29 Phase 6 / 21: a Squad-team PR outside a project step is
            # checked like a step's PR before it is handed over (initiatives/ops_pr.py)
            try:
                from initiatives import ops_pr as _ops_pr
                _t3 = _asyncio.create_task(_ops_pr.on_webhook(payload, signed=signed))
                _MERGED_FINAL_TASKS.add(_t3)
                _t3.add_done_callback(_MERGED_FINAL_TASKS.discard)
            except Exception as _op_err:  # noqa: BLE001
                _log.warning("github_app.ops_pr_failed", error=str(_op_err)[:200])
        if action == "synchronize" and signed:
            # sq-gate-recheck 2026-11-18: a new commit on a Squad PR head
            # (a migration follow-up, a repair, …) re-runs the contract check and the success
            # gate on that head; until the check ran the head shows "pending", never "failure".
            try:
                from v2.contracts import head_moved as _hm
                _hpr = payload.get("pull_request") or {}
                _hd = _hpr.get("head") or {}
                if _hm.enabled() and _hm.is_squad_branch(_hd.get("ref")):
                    _hm.schedule(_hm.on_head_moved(repo or "", pr_number, str(_hd.get("sha") or ""),
                                                   str(_hd.get("ref") or ""),
                                                   before_sha=str(payload.get("before") or "")))
            except Exception as _hm_err:  # noqa: BLE001
                _log.warning("github_app.head_moved_failed", error=str(_hm_err)[:200])
        if action == "closed":
            # Final request status at merge (v2/merged_final_state,
            # merged-final-state). Detached so GitHub gets its 200 fast;
            # the handler never raises and dedups replays itself.
            try:
                from v2 import merged_final_state as _mfs
                _t = _asyncio.create_task(_mfs.handle_pull_request(payload, signed=signed))
                _MERGED_FINAL_TASKS.add(_t)
                _t.add_done_callback(_MERGED_FINAL_TASKS.discard)
            except Exception as _mf_err:  # noqa: BLE001
                _log.warning("github_app.merged_final_failed", error=str(_mf_err)[:200])
            # specs.merged_at + atlas re-index on merge — the same path as the
            # repo webhook (webhooks/github.on_pr_merged; idempotent across
            # both + redeliveries). Signed deliveries only: an unsigned
            # (legacy fail-open) payload must not mutate state.
            _pr = payload.get("pull_request") or {}
            if _pr.get("merged") and signed:
                try:
                    from webhooks.github import on_pr_merged as _on_merged
                    _t2 = _asyncio.create_task(_on_merged(
                        repo or "", _pr.get("html_url") or "", pr_number,
                        source="github_app"))
                    _MERGED_FINAL_TASKS.add(_t2)
                    _t2.add_done_callback(_MERGED_FINAL_TASKS.discard)
                except Exception as _om_err:  # noqa: BLE001
                    _log.warning("github_app.pr_merged_failed", error=str(_om_err)[:200])

    return {"ok": True}


# ══════════════════════════════════════════════════════════════════════════════
# Helper Functions
# ══════════════════════════════════════════════════════════════════════════════

def _schedule_greenfield(installation_id, repos: list) -> None:
    """Detached initiatives.greenfield.on_repos_added (never raises; GitHub
    gets its 200 at once)."""
    try:
        from initiatives import greenfield as _gf
        _rows = [{"full_name": r.get("full_name"), "name": r.get("name"),
                  "created_at": r.get("created_at") or ""}
                 for r in repos if isinstance(r, dict) and r.get("full_name")]
        if not _rows:
            return
        _t = _asyncio.create_task(_gf.on_repos_added(installation_id, _rows))
        _MERGED_FINAL_TASKS.add(_t)
        _t.add_done_callback(_MERGED_FINAL_TASKS.discard)
    except Exception as _gf_err:  # noqa: BLE001
        _log.warning("github_app.greenfield_schedule_failed", error=str(_gf_err)[:200])


async def _confirm_installation_event(installation_id, action: str) -> bool:
    """For UNSIGNED deliveries: ask GitHub whether the installation really
    is deleted (404) / suspended (suspended_at set) before we unbind it from
    a tenant. Any doubt -> False (keep the binding)."""
    try:
        inst = await _fetch_installation(int(installation_id))
    except GitHubAPIError as e:
        _log.info("github_app.webhook_confirm_lookup", installation_id=installation_id,
                  action=action, status=e.status_code)
        return action == "deleted" and e.status_code == 404
    except Exception as e:
        _log.warning("github_app.webhook_confirm_failed", installation_id=installation_id, error=str(e)[:200])
        return False
    if action == "suspend":
        return bool((inst or {}).get("suspended_at"))
    return False


def _same_installation(a, b) -> bool:
    """int-normalised id compare (stored ids may be int or str)."""
    sa = str(a if a is not None else "").strip()
    sb = str(b if b is not None else "").strip()
    return sa.isdigit() and sb.isdigit() and int(sa) == int(sb)


def _get_caller_identity(request: Request) -> Optional[dict]:
    """Who is calling: {tenant_id, user_id, email, via} or None.

    1. Session cookie (Google OAuth) — user_id from the session row.
    2. Admin token (header / cookie) — first tenant, user "admin-token"
       (legacy operator behaviour, unchanged).
    """
    session_token = request.cookies.get("session")
    if session_token:
        try:
            from api.auth import get_session
            session = get_session(session_token)
            if session and session.get("tenant_id"):
                return {
                    "tenant_id": session["tenant_id"],
                    "user_id": str(session.get("user_id") or session.get("email") or ""),
                    "email": session.get("email") or "",
                    "via": "session",
                }
        except Exception:
            pass

    admin_token = request.headers.get("x-admin-token") or request.cookies.get("admin_token", "")
    if admin_token:
        try:
            from security.admin_credentials import static_token_ok
            if static_token_ok(admin_token, request, where="github_app_caller"):
                from identity.resolver import load_json
                tenants = load_json("tenants")
                if tenants:
                    return {
                        "tenant_id": next(iter(tenants)),
                        "user_id": "admin-token",
                        "email": "",
                        "via": "admin-token",
                    }
        except Exception:
            pass

    return None


def _get_tenant_from_session(request: Request) -> Optional[str]:
    """Get tenant_id from session cookie or admin token."""
    caller = _get_caller_identity(request)
    if caller:
        return caller["tenant_id"]
    return None


# Installation storage - supports multiple installations (personal + orgs)
def _save_installation(tenant_id: str, installation: dict):
    """Add GitHub installation to tenant (supports multiple)."""
    from identity.resolver import load_json, save_json

    tenants = load_json("tenants")
    if tenant_id not in tenants:
        tenants[tenant_id] = {"id": tenant_id}

    # Migrate from single object to array if needed
    existing = tenants[tenant_id].get("github_app")
    if existing and not isinstance(existing, list):
        existing = [existing]
    elif not existing:
        existing = []

    # Check if this installation already exists (update it)
    installation_id = installation["installation_id"]
    found = False
    for i, inst in enumerate(existing):
        if inst.get("installation_id") == installation_id:
            existing[i] = installation
            found = True
            break

    if not found:
        existing.append(installation)

    tenants[tenant_id]["github_app"] = existing
    save_json("tenants", tenants)

    print(f"[github_app] Saved installation for tenant {tenant_id}: {installation['account_login']} (total: {len(existing)})")


def _get_installations(tenant_id: str) -> list:
    """Get all GitHub installations for tenant."""
    from identity.resolver import load_json

    tenants = load_json("tenants")
    tenant = tenants.get(tenant_id, {})
    github_app = tenant.get("github_app")

    # Handle legacy single object format
    if github_app and not isinstance(github_app, list):
        return [github_app]

    return github_app or []


def _installation_account_login(inst: dict) -> str:
    """Return the lowercase GitHub account login for an installation
    row, tolerating BOTH stored shapes:

    Phase D: D1.
      - nested:  {"account": {"login": "Owner"}, "installation_id": N}
      - flat:    {"account_login": "Owner",        "installation_id": N}

    Real prod data on Alex Example's Workspace + Example uses the FLAT
    shape (set by `_save_installation` lines 233-245); the nested-only
    read in `get_token_for_tenant` line 733 + `_resolve_atlas_chain`
    legacy lookup never matched → multi-installation tenants always
    fell through to "first installation" and served the wrong token
    for the second-touched repo. Helper unifies both reads.
    """
    if not isinstance(inst, dict):
        return ""
    _nested = inst.get("account")
    login_nested = (
        _nested.get("login") if isinstance(_nested, dict) else None
    )
    login_flat = inst.get("account_login")
    return (login_nested or login_flat or "").strip().lower()


def is_user_account(tenant_id: str, repo_full_name: str = "") -> bool:
    """Return True when the matching installation's `account_type` is
    `"User"` (personal GitHub account) rather than `"Organization"`.

    Phase D: D13 — pre-fix `account_type` was collected at install
    time but never read. Org-only code paths (branch-protection
    enforcement, CODEOWNERS approval requirements, org-level
    permission checks) silently no-op on User installations and
    operators couldn't tell which case applied. Centralizing the
    check here is step 1; callers gate org-only behavior on
    `not is_user_account(tid, repo)`.

    When `repo_full_name` is provided, returns the type of the
    installation matching the repo's owner (multi-installation
    tenant). Otherwise returns the type of the first installation.

    Empty / unknown returns False (i.e. treat as Organization —
    conservative: org-only paths run unless we KNOW it's a User).
    """
    insts = _get_installations(tenant_id)
    if not insts:
        return False
    target_owner = (
        repo_full_name.split("/", 1)[0].lower()
        if repo_full_name and "/" in repo_full_name
        else None
    )
    candidate = None
    if target_owner:
        for inst in insts:
            if _installation_account_login(inst) == target_owner:
                candidate = inst
                break
    if candidate is None:
        candidate = insts[0]
    if not isinstance(candidate, dict):
        return False
    return (candidate.get("account_type") or "").strip().lower() == "user"


def _find_tenant_by_installation(installation_id: int) -> Optional[str]:
    """Inverse map: given an installation_id (from a GitHub webhook
    payload), return the tenant_id that owns it. Returns None if no
    tenant has this installation.

    Phase D: D4 — the webhook delivery has no tenant context (GitHub
    only knows the installation_id). Pre-fix every callsite scanned
    `tenants` by hand → easy to introduce drift. Centralized here.
    """
    if not installation_id:
        return None
    try:
        from identity.resolver import load_json
        tenants = load_json("tenants") or {}
        target_int = int(installation_id)
        for tid, tenant in tenants.items():
            if not isinstance(tenant, dict):
                continue
            for inst in _get_installations(tid):
                if isinstance(inst, dict) and int(inst.get("installation_id") or 0) == target_int:
                    return tid
    except Exception as e:
        print(f"[github_app] _find_tenant_by_installation({installation_id}) failed: {e}", flush=True)
    return None


def _get_installation(tenant_id: str) -> Optional[dict]:
    """Get first GitHub installation (for backward compatibility)."""
    installations = _get_installations(tenant_id)
    return installations[0] if installations else None


def _remove_installation(tenant_id: str, installation_id: int = None):
    """Remove GitHub installation(s) from tenant."""
    from identity.resolver import load_json, save_json

    tenants = load_json("tenants")
    if tenant_id not in tenants:
        return

    if installation_id:
        # Remove specific installation (int-normalised: stored ids may be str)
        existing = _get_installations(tenant_id)
        existing = [
            i for i in existing
            if not (isinstance(i, dict) and _same_installation(i.get("installation_id"), installation_id))
        ]
        tenants[tenant_id]["github_app"] = existing if existing else None
    else:
        # Remove all installations + the legacy OAuth/PAT token. Set to None
        # rather than pop(): save_json -> db.update_tenant only writes the keys
        # present, so a popped key was never actually cleared in Postgres.
        tenants[tenant_id]["github_app"] = None
        tenants[tenant_id]["github_token"] = None
        if "github_connected" in tenants[tenant_id]:
            tenants[tenant_id]["github_connected"] = False

    save_json("tenants", tenants)


# ══════════════════════════════════════════════════════════════════════════════
# Token Provider for Indexer
# ══════════════════════════════════════════════════════════════════════════════

async def get_token_for_tenant(tenant_id: str, repo_full_name: str = None) -> Optional[str]:
    """
    Get a GitHub token for the given tenant.
    Used by the indexer to access repos.

    Args:
        tenant_id: The tenant ID
        repo_full_name: Optional repo "owner/repo" to find the best installation

    Returns installation token if GitHub App is connected,
    falls back to PAT if configured.
    """
    if __import__("githost").is_local():   # SQ_GIT_HOST=local: no GitHub App; githost builds the URLs
        from identity.github_token import LOCAL_HOST_TOKEN
        return LOCAL_HOST_TOKEN
    from identity.resolver import load_json

    # Try GitHub App first (preferred)
    # Use _get_installations to handle both legacy single object and new array format
    installations = _get_installations(tenant_id)

    if installations:
        # If repo_full_name provided, try to find matching installation.
        # Phase D: D1 — use `_installation_account_login` so we tolerate
        # both the nested `account.login` shape and the flat
        # `account_login` shape that real prod tenants use. Pre-fix the
        # nested-only check below matched no installations on tenants
        # written with the flat shape, falling through to first-
        # installation and serving the wrong token for the second repo.
        if repo_full_name:
            owner = repo_full_name.split("/")[0].lower() if "/" in repo_full_name else None
            for inst in installations:
                account_login = _installation_account_login(inst)
                if account_login and account_login == owner:
                    try:
                        token = await get_installation_token(inst["installation_id"])
                        print(f"[github_app] Got token from installation {account_login} for {repo_full_name}")
                        return token
                    except Exception as e:
                        print(f"[github_app] Failed to get token from {account_login}: {e}")

        # No repo match or no repo specified - try first installation
        first_inst = installations[0]
        if first_inst.get("installation_id"):
            try:
                token = await get_installation_token(first_inst["installation_id"])
                account = _installation_account_login(first_inst) or "unknown"
                print(f"[github_app] Got token from first installation ({account})")
                return token
            except Exception as e:
                print(f"[github_app] Failed to get installation token: {e}")

    # Fall back to PAT
    tenants = load_json("tenants")
    tenant = tenants.get(tenant_id, {})
    pat = tenant.get("github_token")
    if pat:
        print(f"[github_app] Using PAT fallback for tenant {tenant_id}")
    return pat
