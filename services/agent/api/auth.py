"""
api/auth.py — Authentication & Onboarding API
Google OAuth, plan selection, session management
"""
import json
import os
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv

load_dotenv()  # Load .env file

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel

from identity.resolver import load_json, save_json
from security.session_tokens import hash_session_token

router = APIRouter(prefix="/auth", tags=["auth"])

# ── Config ────────────────────────────────────────────────────────────────
GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "")
APP_URL = os.getenv("APP_URL", "http://localhost:8080")
# PORTAL_URL = Next.js customer portal URL. Must be set explicitly; APP_URL
# usually points at the agent's own origin, which would silently bounce users
# back into the legacy FastAPI HTML dashboard instead of the Next.js portal.
PORTAL_URL = os.getenv("PORTAL_URL", "").rstrip("/")
# ADMIN_URL = Next.js ops-center URL. Sends admins back to the ops center after
# Google login (dest=admin). Falls back to PORTAL_URL when unset.
ADMIN_URL = os.getenv("ADMIN_URL", "").rstrip("/")
# GOOGLE_REDIRECT_URI override — Google OAuth accepts http://localhost
# callbacks, so in local dev we don't need APP_URL (which often points at
# an ngrok HTTPS tunnel set up for Slack). When unset, falls back to APP_URL.
_GOOGLE_REDIRECT_URI = (
    os.getenv("GOOGLE_REDIRECT_URI", "").rstrip("/")
    or f"{APP_URL}/auth/google/callback"
)
SESSION_SECRET = os.getenv("SESSION_SECRET", secrets.token_hex(32))


def _cookie_secure(request: Optional[Request] = None) -> bool:
    """`Secure` flag for auth cookies (`session`, `admin_token`).

    True whenever the public origin is https (APP_URL / PORTAL_URL / ADMIN_URL)
    or the request itself arrived over https (directly, or via the
    X-Forwarded-Proto set by the load balancer). Only plain-http local dev
    gets a non-Secure cookie.
    """
    if any(u.startswith("https://") for u in (APP_URL, PORTAL_URL, ADMIN_URL)):
        return True
    if request is not None:
        if request.url.scheme == "https":
            return True
        fwd = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
        if fwd == "https":
            return True
    return False


# Cookie policy (W1 security, 2026-10-20). In prod every app is same-origin
# behind one nginx (/ → portal, /ops → admin, /api + /auth → agent), so auth
# cookies never need to cross origins:
#   - `session` stays SameSite=Lax: it is set at the end of the Google OAuth
#     redirect chain, which starts cross-site; a Strict cookie would not be
#     sent on the first portal navigation after login.
#   - `admin_token` is only ever set by a same-origin fetch (POST
#     /auth/admin-login) and only read by same-origin fetches, so it is Strict.
# Both are HttpOnly; CSRF for cookie-authenticated mutations is enforced by
# security/csrf.py (Origin/Referer must be same-origin or allowlisted).
SESSION_COOKIE_SAMESITE = "lax"
ADMIN_COOKIE_SAMESITE = "strict"


# Plans a self-serve signup may land on directly (billing/plans.py keys). Excludes
# enterprise/internal (exempt from the cards gate — never self-selectable) and the
# legacy free/pro/team keys. The chosen plan is recorded on the tenant as intent;
# real entitlement only flips on a completed Stripe checkout.
#
# Pricing v2 (2026-08-26): the UNION of the new ladder (spark/builder/team/studio)
# AND the legacy keys — validate against the union, never a replacement, so old
# OAuth links / bookmarks / mid-checkout sessions on starter/growth/scale keep
# working (the P1.3 silent-coercion lesson). The pricing PAGE only shows v2.
_SELF_SERVE_PLANS = frozenset({
    "free", "starter", "team", "business",                 # Option B ladder (2026-10-30)
    "pay_per_fix", "spark", "builder", "studio", "growth", "scale",  # old links → still accepted
})

# Always use path relative to this file, not from env (env may have relative path issues)
DATA_PATH = Path(__file__).parent.parent / "data"


# ── Session Management (PostgreSQL) ──────────────────────────────────────

def create_session(user_id: str, tenant_id: str, email: str, name: str, plan: str = "free") -> str:
    """Create a new session and return the RAW session token (for the cookie).

    Only sha256(token) is persisted (`sessions.token_hash`); the raw value
    never touches the DB — see security/session_tokens.py.
    """
    import uuid

    import db
    token = secrets.token_urlsafe(32)
    session_id = str(uuid.uuid4())
    expires = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()
    with db.get_cursor() as cur:
        cur.execute("""
            INSERT INTO sessions (id, token_hash, user_id, tenant_id, data, created_at, expires_at)
            VALUES (%s, %s, %s, %s, %s, NOW(), %s)
            ON CONFLICT (token_hash) DO NOTHING
        """, (session_id, hash_session_token(token), user_id, tenant_id, json.dumps({
            "email": email, "name": name, "plan": plan,
        }), expires))
    return token


def get_session(token: str) -> Optional[dict]:
    """Get session by RAW token (cookie / header) from PostgreSQL.

    The token is hashed before the lookup; a raw token stored directly in the
    DB therefore never authenticates.
    """
    if not token:
        return None
    import db
    with db.get_cursor() as cur:
        cur.execute(
            "SELECT * FROM sessions WHERE token_hash = %s AND (expires_at IS NULL OR expires_at > NOW())",
            (hash_session_token(token),)
        )
        row = cur.fetchone()
        if not row:
            return None
        result = dict(row)
        # Never hand the stored credential (hash, or a stray legacy raw
        # token) to callers — session dicts get logged / serialized.
        result.pop("token_hash", None)
        result.pop("token", None)
        # Merge data JSON into result for backward compat
        data = result.get("data") or {}
        if isinstance(data, str):
            data = json.loads(data)
        result.update(data)
        return result


def get_current_user(request: Request) -> Optional[dict]:
    """Get current user from session cookie or header"""
    token = request.cookies.get("session") or request.headers.get("X-Session-Token")
    return get_session(token)


def require_auth(request: Request) -> dict:
    """Dependency that requires authentication"""
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return user


# ── Plans ─────────────────────────────────────────────────────────────────
PLANS = {
    "free": {"name": "Free", "price": 0, "users": 1, "repos": 1, "requests": 50},
    "pro": {"name": "Pro", "price": 29, "users": 1, "repos": 3, "requests": 500},
    "team": {"name": "Team", "price": 99, "users": 10, "repos": 10, "requests": 2000},
    "enterprise": {"name": "Enterprise", "price": 0, "users": -1, "repos": -1, "requests": -1},
}


# ── Models ────────────────────────────────────────────────────────────────
class PlanSelection(BaseModel):
    plan: str


class OnboardingStep(BaseModel):
    step: str
    data: dict


# ── Google OAuth ──────────────────────────────────────────────────────────
@router.get("/google")
async def google_login(plan: str = Query("free"), ref: str = Query(""), dest: str = Query("")):
    """Redirect to Google OAuth with plan (and optional referral code) in state.
    dest='admin' routes the user back to the ops center after login."""
    if not GOOGLE_CLIENT_ID:
        raise HTTPException(status_code=500, detail="Google OAuth not configured")

    ref_safe = (ref or "").strip().upper()[:12]  # max 12 chars, uppercase
    dest_safe = "admin" if (dest or "").strip().lower() == "admin" else ""
    state = f"{plan}:{secrets.token_urlsafe(16)}:{ref_safe}:{dest_safe}"

    params = {
        "client_id": GOOGLE_CLIENT_ID,
        "redirect_uri": _GOOGLE_REDIRECT_URI,
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "access_type": "offline",
        "prompt": "consent",
    }

    url = "https://accounts.google.com/o/oauth2/v2/auth?" + "&".join(
        f"{k}={v}" for k, v in params.items()
    )
    return RedirectResponse(url)


@router.get("/google/callback")
async def google_callback(code: str, state: str, request: Request):
    """Handle Google OAuth callback"""
    if not GOOGLE_CLIENT_ID or not GOOGLE_CLIENT_SECRET:
        raise HTTPException(status_code=500, detail="Google OAuth not configured")

    # Extract plan and optional referral code from state  ({plan}:{nonce}:{ref})
    parts = state.split(":")
    plan = parts[0] if parts else "pay_per_fix"
    ref_code = parts[2].strip() if len(parts) >= 3 else ""
    dest = parts[3].strip() if len(parts) >= 4 else ""
    # Validate against the SELF-SERVE billing plans (billing/plans.py keys). The
    # pricing CTAs pass starter/growth/scale/pay_per_fix; anything else — legacy
    # keys, or a spoofed enterprise/internal (which are exempt from the cards
    # gate) — falls back to pay_per_fix. This is the desired plan captured on the
    # tenant; actual entitlement only flips via a completed Stripe checkout.
    if plan not in _SELF_SERVE_PLANS:
        plan = "free"

    # Exchange code for tokens
    async with httpx.AsyncClient() as client:
        token_resp = await client.post(
            "https://oauth2.googleapis.com/token",
            data={
                "client_id": GOOGLE_CLIENT_ID,
                "client_secret": GOOGLE_CLIENT_SECRET,
                "code": code,
                "grant_type": "authorization_code",
                "redirect_uri": _GOOGLE_REDIRECT_URI,
            },
        )

        if token_resp.status_code != 200:
            raise HTTPException(status_code=400, detail="Failed to exchange code")

        tokens = token_resp.json()
        access_token = tokens["access_token"]

        # Get user info
        user_resp = await client.get(
            "https://www.googleapis.com/oauth2/v2/userinfo",
            headers={"Authorization": f"Bearer {access_token}"},
        )

        if user_resp.status_code != 200:
            raise HTTPException(status_code=400, detail="Failed to get user info")

        user_info = user_resp.json()

    email = user_info["email"]
    name = user_info.get("name", email.split("@")[0])
    google_id = user_info["id"]

    # Find existing user by ANY identifier: google_id, email, or tenant owner
    tenants = load_json("tenants")
    users = load_json("users")
    import db as _auth_db

    existing_user = None
    # 1. Check google_id
    for uid, u in users.items():
        if u.get("google_id") == google_id:
            existing_user = u
            break
    # 2. Check email
    if not existing_user:
        for uid, u in users.items():
            if u.get("email") == email:
                existing_user = u
                break
    # 3. Check tenant owner_email (user exists but has no email/google_id — e.g. phone-only)
    if not existing_user:
        for tid, t in tenants.items():
            if t.get("owner_email") == email:
                owner_id = t.get("owner_id")
                if owner_id and owner_id in users:
                    existing_user = users[owner_id]
                break

    if existing_user:
        # Existing user — update their record with Google info and create session
        user_id = existing_user["id"]
        tenant_id = existing_user.get("tenant_id")

        # Fill in missing fields (user may have been created via phone, now logging in with Google)
        _updates = {}
        if not existing_user.get("email"):
            _updates["email"] = email
        if not existing_user.get("google_id"):
            _updates["google_id"] = google_id
        if not existing_user.get("name") and name:
            _updates["name"] = name
        if _updates:
            _auth_db.update_user(user_id, _updates)

        # If user has no tenant yet, find one they own or create one
        if not tenant_id:
            for tid, t in tenants.items():
                if t.get("owner_id") == user_id or t.get("owner_email") == email:
                    tenant_id = tid
                    _auth_db.update_user(user_id, {"tenant_id": tenant_id})
                    break
    else:

        # New self-serve tenant (or an approved/allowed waitlist email) — create it.
        # 2026-06-02: switched id prefix from `user_*` to `usr_*` to
        # match the new convention in admin.add_user. `user_*` was the
        # legacy synthetic prefix used by Slack auto-link, which created
        # orphans when admin later added the same person by email.
        tenant_id = f"tenant_{secrets.token_hex(8)}"
        user_id = f"usr_{secrets.token_hex(8)}"

        tenants[tenant_id] = {
            "id": tenant_id,
            "name": f"{name}'s Workspace",
            "plan": plan,
            "owner_id": user_id,
            "owner_email": email,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "status": "onboarding",
            "onboarding_step": 1,
        }
        save_json("tenants", tenants)

        users[user_id] = {
            "id": user_id,
            "name": name,
            "email": email,
            "google_id": google_id,
            "tenant_id": tenant_id,
            "role": "owner",
            "id_type": "email",
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        save_json("users", users)

        memberships = load_json("memberships")
        memberships[user_id] = {"projects": {"*": "owner"}}
        save_json("memberships", memberships)

        # Mark waitlist entry as converted
        try:
            with _auth_db.get_cursor() as _wl_cur:
                _wl_cur.execute(
                    "UPDATE waitlist SET status = 'converted' WHERE email = %s",
                    (email,),
                )
        except Exception:
            pass

        # Record referral conversion for new signups
        if ref_code:
            try:
                from growth.referrals import record_conversion
                record_conversion(ref_code, email, tenant_id)
            except Exception as _re:
                print(f"[auth] referral conversion error: {_re}")

    # Create session
    session_token = create_session(user_id, tenant_id, email, name, plan)

    # Redirect to portal or legacy app dashboard
    tenant = tenants.get(tenant_id, {})

    if dest == "admin":
        # Ops center: rely on the HttpOnly `session` cookie set below (admin
        # app must be same-origin with the agent via nginx). More secure than
        # the portal's URL-param handoff — no token in the URL.
        _admin_base = ADMIN_URL or PORTAL_URL
        redirect_url = (_admin_base + "/") if _admin_base else "/"
    elif PORTAL_URL:
        # Next.js portal. The portal is same-origin with the agent (nginx), so
        # the HttpOnly `session` cookie set below is all it needs. NEVER put
        # the session token in the URL: it leaked into nginx logs / browser
        # history and let anyone plant their session in a victim's browser
        # (session fixation via /?session=<token>).
        redirect_url = f"{PORTAL_URL}/"
    elif tenant.get("status") == "onboarding":
        redirect_url = "/onboarding"
    else:
        redirect_url = "/app"

    response = RedirectResponse(url=redirect_url, status_code=302)
    response.set_cookie(
        key="session",
        value=session_token,
        httponly=True,
        secure=_cookie_secure(request),
        samesite=SESSION_COOKIE_SAMESITE,
        path="/",
        max_age=30 * 24 * 60 * 60,  # 30 days
    )
    return response


@router.get("/me")
async def get_me(request: Request):
    """Get current user info"""
    user = get_current_user(request)
    if not user:
        return JSONResponse({"authenticated": False}, status_code=200)

    tenant_id = user["tenant_id"]
    tenant = load_json("tenants").get(tenant_id, {})

    # 2026-05-11 SECURITY: strict tenant match. Live DB audit confirmed
    # 0 untenanted workspaces / projects, so the legacy `or not tenant_id`
    # fallback is no longer needed — and was a latent footgun (any future
    # row without tenant_id would have leaked to every tenant).
    all_workspaces = load_json("workspaces")
    tenant_workspaces = {
        wid: w for wid, w in all_workspaces.items()
        if w.get("tenant_id") == tenant_id
    }

    all_projects = load_json("projects")
    tenant_projects = []
    for pid, p in all_projects.items():
        if p.get("tenant_id") == tenant_id:
            workspace_id = p.get("workspace_id", "")
            workspace_name = tenant_workspaces.get(workspace_id, {}).get("name", "Default")
            repos = p.get("repos", {})
            tenant_projects.append({
                "id": pid,
                "name": p.get("name", pid),
                "workspace_id": workspace_id,
                "workspace": workspace_name,
                "repos": repos,
                "repo_count": len(repos) if isinstance(repos, dict) else len(repos or [])
            })

    # Convert workspaces to list format for response
    tenant_workspaces_list = [
        {"id": wid, "name": w.get("name", wid)}
        for wid, w in tenant_workspaces.items()
    ]

    # 2026-10-31: the portal must know whether this session passes the admin
    # gate BEFORE it calls admin-only endpoints — members used to fetch
    # /api/v1/workspaces + /api/v1/projects on every dashboard load (and every
    # 30s), get 403 and see a red "admin role required" banner. Same rule as
    # security.admin_roles (fails closed → is_admin False).
    is_admin = False
    try:
        from security.admin_roles import session_admin_role  # noqa: PLC0415
        is_admin = bool(session_admin_role(user))
    except Exception as e:  # noqa: BLE001 — fail closed, but say why
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("api.auth").warning("auth_me.admin_role_failed", error=type(e).__name__)
        is_admin = False

    return {
        "authenticated": True,
        "user": {
            "id": user["user_id"],
            "email": user["email"],
            "name": user["name"],
            "is_admin": is_admin,
        },
        "tenant": {
            "id": tenant_id,
            "name": tenant.get("name", ""),
            "plan": user["plan"],
            "status": tenant.get("status", "active"),
            "onboarding_step": tenant.get("onboarding_step", 0),
            "workspaces": tenant_workspaces_list,
            "projects": tenant_projects,
            "github_connected": tenant.get("github_connected", False),
            "primary_channel": tenant.get("primary_channel", ""),
            "integrations": tenant.get("integrations", []),
        },
    }


@router.post("/logout")
async def logout(request: Request, response: Response):
    """Logout: revoke the session row in PostgreSQL + clear the
    HttpOnly session cookie.

    2026-05-11 fix: the previous body called `_load_sessions()` /
    `_save_sessions()` — file-based helpers from a pre-DB design that
    were never implemented after sessions moved to PostgreSQL (their
    presence was tagged `# noqa: F821 — TODO`). Calling this endpoint
    raised NameError before reaching the cookie-delete line. Combined
    with the client-side `logout()` not actually calling this endpoint
    (it tried `document.cookie = "session=; ..."` which can't touch
    HttpOnly cookies), customers were unable to log out — the
    middleware kept seeing the session cookie and bounced them right
    back to dashboard on any navigation.
    """
    token = request.cookies.get("session")
    if token:
        try:
            import db
            with db.get_cursor() as cur:
                cur.execute(
                    "DELETE FROM sessions WHERE token_hash = %s",
                    (hash_session_token(token),),
                )
        except Exception as _e:
            # Don't fail the logout on a session-table cleanup error —
            # clearing the cookie is what unblocks the user. Log it.
            print(f"[auth.logout] session row delete failed (non-fatal): {_e}", flush=True)

    response = JSONResponse({"ok": True})
    # Attributes must match the set_cookie call at line 331-338 or the
    # browser won't actually delete (cookies are matched by name + path
    # + domain when deleting). HttpOnly + secure + samesite are
    # mirror-image of the original.
    response.delete_cookie(
        key="session",
        path="/",
        secure=_cookie_secure(request),
        samesite=SESSION_COOKIE_SAMESITE,
        httponly=True,
    )
    # 2026-05-11 — also clear the admin_token cookie. Set by main.py
    # on a `?token=ADMIN_WEB_TOKEN` direct-link login (line 1390 sets
    # it as HttpOnly with path=/). Pre-fix, sign-out only cleared the
    # `session` cookie — a viewer who'd used the admin token bypass
    # would stay "logged in" via that path even after sign-out.
    response.delete_cookie(
        key="admin_token",
        path="/",
        secure=_cookie_secure(request),
        samesite=ADMIN_COOKIE_SAMESITE,
        httponly=True,
    )
    return response


# ── Onboarding API ────────────────────────────────────────────────────────
@router.get("/onboarding/status")
async def get_onboarding_status(user: dict = Depends(require_auth)):
    """Get current onboarding status"""
    tenant_id = user["tenant_id"]
    tenant = load_json("tenants").get(tenant_id, {})

    # 2026-05-11 SECURITY: strict tenant match (see workspaces above).
    all_projects = load_json("projects")
    tenant_projects = [
        {"id": pid, "name": p.get("name", pid)}
        for pid, p in all_projects.items()
        if p.get("tenant_id") == tenant_id
    ]

    return {
        "step": tenant.get("onboarding_step", 1),
        "completed": tenant.get("status") == "active",
        "data": {
            "github_connected": bool(tenant.get("github_connected")),
            "channel_connected": bool(tenant.get("channel_connected")),
            "integrations": tenant.get("integrations", []),
            "projects": tenant_projects,
        },
    }


@router.post("/onboarding/step")
async def update_onboarding_step(step: OnboardingStep, user: dict = Depends(require_auth)):
    """Update onboarding progress"""
    tenants = load_json("tenants")
    tenant_id = user["tenant_id"]

    if tenant_id not in tenants:
        raise HTTPException(status_code=404, detail="Tenant not found")

    tenant = tenants[tenant_id]

    # Process step
    if step.step == "github":
        tenant["github_connected"] = True
        # DEPRECATED legacy PAT step: new raw PATs are no longer stored
        #. The
        # onboarding UI uses the GitHub App ({"method": "github_app"}); an
        # existing stored PAT is left untouched (read path kept for back-compat).
        from security.legacy_pat import accept_new_tenant_pat
        if accept_new_tenant_pat(tenant_id, step.data.get("token"), source="onboarding"):
            tenant["github_token"] = step.data.get("token", "")
        tenant["onboarding_step"] = 2

    elif step.step == "channel":
        tenant["channel_connected"] = True
        tenant["primary_channel"] = step.data.get("channel", "web")
        tenant["onboarding_step"] = 3

    elif step.step == "integrations":
        tenant["integrations"] = step.data.get("integrations", [])
        tenant["onboarding_step"] = 4

    elif step.step == "workspace":
        # New flow: workspace with multiple projects
        workspaces_db = load_json("workspaces")
        projects_db = load_json("projects")

        workspace_name = step.data.get("workspace", "Default Workspace")
        projects_data = step.data.get("projects", [])

        # Create workspace
        workspace_id = f"ws_{secrets.token_hex(4)}"
        workspaces_db[workspace_id] = {
            "id": workspace_id,
            "tenant_id": tenant_id,
            "name": workspace_name,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        save_json("workspaces", workspaces_db)

        # Queue jobs for background processing
        queued_jobs = []

        from entitlements import check as _ent_check  # Option B: codebase cap
        _d = _ent_check(tenant_id, "codebases", adding=sum(len(pd.get("repos") or []) for pd in projects_data))
        if not _d.allowed:
            raise HTTPException(status_code=403, detail=_d.message)
        # Create each project
        for proj_data in projects_data:
            project_name = proj_data.get("name", "Project")
            repos_data = proj_data.get("repos", [])

            project_id = f"proj_{secrets.token_hex(4)}"
            repos = {}
            for r in repos_data:
                repo_alias = r.get("alias", r.get("url", "").split("/")[-1].replace(".git", ""))
                full_repo = r.get("url", "")
                try:
                    from shared_utils import normalize_repo_url
                    full_repo = normalize_repo_url(full_repo)
                except Exception:
                    pass
                repos[repo_alias] = {
                    "url": full_repo,
                    "branch": r.get("branch", "main"),
                }

            projects_db[project_id] = {
                "id": project_id,
                "tenant_id": tenant_id,
                "workspace_id": workspace_id,
                "name": project_name,
                "repos": repos,
                "allowed_tools": ["read_file", "list_branches", "search_codebase", "create_file", "edit_file", "create_branch", "create_pull_request", "request_approval"],
                "requires_approval": ["create_pull_request", "edit_file", "create_file"],
                "default_branch": "main",
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            save_json("projects", projects_db)

            # Create project folder
            try:
                from workspace.project_init import init_project_workspace
                init_project_workspace(project_id, project_name, tenant_id)
            except Exception:
                pass

            # Queue background jobs for each repo
            try:
                from background.jobs import queue_repo_setup
                for repo_alias, repo_info in repos.items():
                    full_repo = repo_info.get("url", "")
                    if full_repo:
                        job_id = queue_repo_setup(
                            tenant_id=tenant_id,
                            workspace_id=workspace_id,
                            project_id=project_id,
                            repo_name=repo_alias,
                            full_repo=full_repo
                        )
                        queued_jobs.append(job_id)
                        print(f"[onboarding] Queued job {job_id} for {project_id}/{repo_alias}")
            except Exception as e:
                print(f"[onboarding] Failed to queue jobs: {e}")

        # Queue workspace aggregation (runs after repos are done)
        try:
            from background.jobs import queue_workspace_aggregation
            queue_workspace_aggregation(tenant_id, workspace_id)
        except Exception:
            pass

        tenant["onboarding_step"] = 5
        tenant["current_workspace_id"] = workspace_id

    elif step.step == "project":
        # Legacy single project flow (kept for backward compatibility)
        workspaces = load_json("workspaces")
        projects = load_json("projects")

        workspace_name = step.data.get("workspace", "Default Workspace")
        project_name = step.data.get("name", "Project")
        repos_data = step.data.get("repos", [])

        # Create or find workspace
        workspace_id = None
        for wid, ws in workspaces.items():
            if ws.get("tenant_id") == tenant_id and ws.get("name") == workspace_name:
                workspace_id = wid
                break

        if not workspace_id:
            workspace_id = f"ws_{secrets.token_hex(4)}"
            workspaces[workspace_id] = {
                "id": workspace_id,
                "tenant_id": tenant_id,
                "name": workspace_name,
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            save_json("workspaces", workspaces)

        from entitlements import check as _ent_check  # Option B: codebase cap
        _d = _ent_check(tenant_id, "codebases", adding=len(repos_data or []))
        if repos_data and not _d.allowed:
            raise HTTPException(status_code=403, detail=_d.message)
        # Create project
        project_id = f"proj_{secrets.token_hex(4)}"
        repos = {}
        for r in repos_data:
            repo_alias = r.get("alias", r.get("url", "").split("/")[-1].replace(".git", ""))
            _url = r.get("url", "")
            try:
                from shared_utils import normalize_repo_url
                _url = normalize_repo_url(_url)
            except Exception:
                pass
            repos[repo_alias] = {
                "url": _url,
                "branch": r.get("branch", "main"),
            }

        projects[project_id] = {
            "id": project_id,
            "tenant_id": tenant_id,
            "workspace_id": workspace_id,
            "name": project_name,
            "repos": repos,
            "allowed_tools": ["read_file", "list_branches", "search_codebase", "create_file", "edit_file", "create_branch", "create_pull_request", "request_approval"],
            "requires_approval": ["create_pull_request", "edit_file", "create_file"],
            "default_branch": "main",
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        save_json("projects", projects)

        # Create tenant-isolated project folder structure
        try:
            from workspace.project_init import init_project_workspace
            init_project_workspace(project_id, project_name, tenant_id)
        except Exception:
            pass  # Non-fatal - folder can be created later

        # Queue background jobs for each repo
        try:
            from background.jobs import queue_repo_setup
            for repo_alias, repo_info in repos.items():
                full_repo = repo_info.get("url", "")
                if full_repo:
                    queue_repo_setup(tenant_id, workspace_id, project_id, repo_alias, full_repo)
        except Exception as e:
            print(f"[onboarding] Failed to queue jobs: {e}")

        tenant["onboarding_step"] = 5

    elif step.step == "complete":
        tenant["status"] = "active"
        tenant["onboarding_step"] = 0
        tenant["completed_at"] = datetime.now(timezone.utc).isoformat()

    tenants[tenant_id] = tenant
    save_json("tenants", tenants)

    return {"ok": True, "step": tenant.get("onboarding_step", 0)}


@router.post("/onboarding/skip")
async def skip_onboarding(user: dict = Depends(require_auth)):
    """Skip remaining onboarding steps"""
    tenants = load_json("tenants")
    tenant_id = user["tenant_id"]

    if tenant_id in tenants:
        tenants[tenant_id]["status"] = "active"
        tenants[tenant_id]["onboarding_step"] = 0
        tenants[tenant_id]["skipped_at"] = datetime.now(timezone.utc).isoformat()
        save_json("tenants", tenants)

    return {"ok": True}


# ── Plan Selection ────────────────────────────────────────────────────────
@router.get("/plans")
async def get_plans():
    """Get available plans"""
    return {"plans": PLANS}


@router.post("/plans/select")
async def select_plan(selection: PlanSelection, user: dict = Depends(require_auth)):
    """Update user's plan"""
    if selection.plan not in PLANS:
        raise HTTPException(status_code=400, detail="Invalid plan")

    tenants = load_json("tenants")
    tenant_id = user["tenant_id"]

    if tenant_id in tenants:
        tenants[tenant_id]["plan"] = selection.plan
        save_json("tenants", tenants)

    return {"ok": True, "plan": selection.plan}


# ── Admin JWT Token Exchange ───────────────────────────────────────────────

class AdminTokenRequest(BaseModel):
    admin_token: str


def _static_admin_login_gate(token: str, request, where: str) -> None:
    """Both static-token exchanges (JSON JWT + HttpOnly cookie) are break-glass
    paths for the static ADMIN_WEB_TOKEN. Retired 2026-11-09: while
    SQ_DISABLE_STATIC_ADMIN_TOKEN is on (default) they answer 403 for ANY
    input (no validity oracle) — operators sign in with Google; scripts use a
    per-tool service token. off = legacy behaviour (rollback)."""
    from security.admin_credentials import static_token_disabled, static_token_matches, static_token_ok

    if static_token_disabled():
        static_token_ok(token, request, where=where)  # logs a still-live caller; never the value
        raise HTTPException(status_code=403, detail="static admin token sign-in is disabled — sign in with Google")
    from security.admin_static_secret import current as _static_value

    if not _static_value():  # Secrets Manager (default) or env (flag off); unreadable = fail closed
        raise HTTPException(status_code=503, detail="Admin auth not configured")
    if not static_token_matches(token):
        raise HTTPException(status_code=401, detail="Invalid admin token")
    static_token_ok(token, request, where=where)

@router.post("/admin-token")
async def exchange_admin_token(body: AdminTokenRequest):
    """
    Exchange a static ADMIN_WEB_TOKEN for a short-lived JWT.

    Returns: { token, expires_in }
    The JWT can be used as: x-admin-token: Bearer <jwt>
    """
    _static_admin_login_gate(body.admin_token, None, where="admin_token_exchange")

    from security.admin_jwt import issue_admin_token, token_ttl_seconds
    jwt_token = issue_admin_token()
    return {"token": jwt_token, "expires_in": token_ttl_seconds()}


@router.post("/admin-login")
async def admin_login(body: AdminTokenRequest, request: Request, response: Response):
    """Validate the static admin token and set a short-lived admin JWT in an
    HttpOnly cookie. Lets the admin SPA authenticate via a cookie the browser's
    JS cannot read (XSS-safe) instead of storing the token in localStorage."""
    _static_admin_login_gate(body.admin_token, request, where="admin_login")

    from security.admin_jwt import issue_admin_token, token_ttl_seconds
    jwt_token = issue_admin_token()
    # The raw token is never echoed back and the JWT is never in the body —
    # only in this HttpOnly cookie, so page JS (and any XSS) cannot read it.
    response.set_cookie(
        key="admin_token",
        value=jwt_token,
        httponly=True,
        secure=_cookie_secure(request),
        samesite=ADMIN_COOKIE_SAMESITE,
        path="/",
        max_age=token_ttl_seconds(),
    )
    return {"ok": True, "expires_in": token_ttl_seconds()}


@router.post("/admin-logout")
async def admin_logout(request: Request, response: Response):
    """Clear the admin session cookie."""
    response.delete_cookie(
        key="admin_token",
        path="/",
        secure=_cookie_secure(request),
        samesite=ADMIN_COOKIE_SAMESITE,
        httponly=True,
    )
    return {"ok": True}
