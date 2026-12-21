"""Reviewed registry of every HTTP/WebSocket route WITHOUT an auth dependency.

Enforced by tests/test_route_auth_registry.py (CI unit job), which builds the
real main.app in a subprocess and walks every route. A route passes when EITHER

  (a) its FastAPI dependant tree contains a callable listed in
      AUTH_DEPENDENCIES below, OR
  (b) it is listed here with an explicit category + reason.

Categories
----------
public           Intentionally anonymous: health probes, login / OAuth
                 redirects + callbacks, static HTML shells, marketing forms.
webhook-signed   Machine-to-machine; the handler verifies an HMAC signature or
                 a shared secret. "verifier" names the function called (or
                 "env:NAME" for an inline compare against that env secret).
in-handler-auth  Auth is done INSIDE the handler body (no Depends).
                 "verifier" names the function called (or "env:NAME").
known-gap        Genuinely unauthenticated and should not be. Tolerated so CI
                 stays green, but printed on every run. Each has a "fix".

For webhook-signed / in-handler-auth the audit parses the handler source and
fails if "verifier" is not actually called (or, for "env:NAME", the env name
is not referenced).

Keys are (methods, path, handler). "methods" is the comma-joined sorted
method set without HEAD ("WS" for websockets, "MOUNT" for mounts); "path" is
the canonical path - the /api/v1/* aliases created by api/versioning.py
resolve to their /api/* entry; "handler" is module.qualname of the endpoint
(two routes can share method+path).

Adding a route without an auth dependency? Add an entry here in the same PR,
with a reason a reviewer can check. Removing one? Delete its entry (stale
entries fail the test).
"""
from __future__ import annotations

from typing import NamedTuple


class RouteAuth(NamedTuple):
    methods: str
    path: str
    handler: str
    category: str
    reason: str
    verifier: str = ""
    fix: str = ""            # known-gap only: recommended remediation
    location: str = ""       # known-gap only: where it lives at review time


CATEGORIES = frozenset({"public", "webhook-signed", "in-handler-auth", "known-gap"})

# ── Dependencies that ENFORCE auth (raise 401/403 on failure) ──────────────
# module.qualname -> level. "super" = platform operator (super-admin email,
# admin JWT or master token); "session" = any logged-in tenant user or admin
# token; "workspace-token" = a workspace-scoped or master admin token.
# NOTE: api.auth.get_current_user is deliberately NOT here - it returns None
# for anonymous callers instead of raising, so as a Depends it gates nothing.
AUTH_DEPENDENCIES: dict[str, str] = {
    "api.admin.verify_super_admin": "super",
    "routers.auth.verify_super_admin": "super",
    "api.db_console._verify_owner": "super",
    "api.admin.verify_admin_token": "session",
    "routers.auth.verify_admin_token": "session",
    "api.auth.require_auth": "session",
    "api.admin.verify_workspace_token": "workspace-token",
}

# In-handler verifiers that are as strong as verify_super_admin.
SUPER_ADMIN_VERIFIERS = frozenset({"verify_super_admin", "_verify_owner"})

# Path prefixes that must be super-admin. Anything weaker is a violation unless
# the route is in TENANT_SCOPED_ADMIN or is a signed machine webhook.
ADMIN_PREFIXES = ("/api/admin/", "/api/ops/")

# The only /api/admin/* routes allowed on the shared tenant gate. Mirrors
# docs/security/day0-route-classification.md and the allowlist in
# tests/test_day0_admin_authz.py: they call verify_admin_token and then filter
# every read/write by the caller's tenant.
TENANT_SCOPED_ADMIN: dict[tuple[str, str], str] = {
}

_FA = "fastapi.applications.FastAPI.setup.<locals>."

ROUTE_REGISTRY: list[RouteAuth] = [
    # ── public: framework / probes / static shells ─────────────────────────
    RouteAuth("GET", "/openapi.json", _FA + "openapi", "public", "FastAPI schema (route metadata only, no data)"),
    RouteAuth("GET", "/docs", _FA + "swagger_ui_html", "public", "Swagger UI shell"),
    RouteAuth("GET", "/docs/oauth2-redirect", _FA + "swagger_ui_redirect", "public", "Swagger UI shell"),
    RouteAuth("GET", "/redoc", _FA + "redoc_html", "public", "ReDoc shell"),
    RouteAuth("MOUNT", "/static", "mount:static", "public", "static assets (admin/static)"),
    RouteAuth("GET", "/health", "main.health", "public", "liveness probe for the ALB; no data"),
    RouteAuth("GET", "/health/live-specs", "main.health_live_specs", "public",
              "deploy guard used by the pre-push hook; counts only, no ids/PII (documented in handler)"),
    RouteAuth("GET", "/ready", "main.ready", "public", "readiness probe; DB ok/error only"),
    RouteAuth("GET", "/api/health", "api.admin.api_health_check", "public", "squad-core liveness for the admin UI; static ok"),
    RouteAuth("GET", "/api/setup/status", "api.setup.setup_status", "public",
              "first-run checklist; booleans + env-var NAMES only, never values"),

    RouteAuth("GET", "/", "main.root", "public", "redirect to portal / app shell"),
    RouteAuth("GET", "/login", "main.login_page", "public", "login page"),
    RouteAuth("GET", "/onboarding", "main.onboarding_page", "public", "static onboarding page"),
    RouteAuth("GET", "/status", "api.admin.health_status_page", "public",
              "static HTML shell; data comes from authed APIs"),
    RouteAuth("GET", "/audit-log", "api.admin.audit_page", "public", "static HTML shell; /api/audit is authed"),
    RouteAuth("GET", "/dashboard", "api.admin.dashboard_page", "public", "static HTML shell"),
    RouteAuth("GET", "/integrations", "api.admin.integrations_page", "public", "static HTML shell"),
    RouteAuth("GET", "/missions", "api.admin.missions_page", "public", "static HTML shell; /api/missions is authed"),
    RouteAuth("GET", "/workspaces-ui", "api.admin.workspaces_ui_page", "public", "static HTML shell"),
    RouteAuth("GET", "/roi", "api.admin.roi_page", "public", "static HTML shell"),
    RouteAuth("GET", "/waitlist", "api.admin.waitlist_page", "public", "static marketing page"),
    # ── public: login / OAuth ──────────────────────────────────────────────
    RouteAuth("GET", "/auth/google", "api.auth.google_login", "public", "starts Google OAuth"),
    RouteAuth("GET", "/auth/google/callback", "api.auth.google_callback", "public",
              "Google OAuth callback (code exchange)"),
    RouteAuth("POST", "/auth/logout", "api.auth.logout", "public", "revokes the caller's own session cookie"),
    RouteAuth("GET", "/auth/plans", "api.auth.get_plans", "public", "static plan catalogue"),
    RouteAuth("POST", "/auth/admin-token", "api.auth.exchange_admin_token", "public",
              "login: exchanges the master token for a JWT (compare_digest in handler)"),
    RouteAuth("POST", "/auth/admin-login", "api.auth.admin_login", "public",
              "login: master token -> HttpOnly admin JWT cookie (compare_digest in handler)"),
    RouteAuth("POST", "/auth/admin-logout", "api.auth.admin_logout", "public", "clears the caller's own admin cookie"),
    RouteAuth("GET", "/api/github/callback", "api.github_oauth.github_callback", "public",
              "GitHub OAuth callback; tenant comes from a server-side one-time state minted by /api/github/connect. "
              "With installation_id (OAuth-on-install) it delegates to api.github_app._bind_installation "
              "(session + signed install state + GET /user/installations)"),
    RouteAuth("GET", "/api/github/callback", "api.github_app.oauth_callback", "public",
              "GitHub App OAuth callback (shadowed by the github_oauth route above); stores nothing tenant-scoped"),
    # ── public: marketing forms ────────────────────────────────────────────
    # ── webhook-signed ─────────────────────────────────────────────────────
    RouteAuth("POST", "/webhook/github", "api.admin.github_webhook", "webhook-signed",
              "HMAC-SHA256 X-Hub-Signature-256 with GITHUB_WEBHOOK_SECRET, else GITHUB_APP_WEBHOOK_SECRET; "
              "fails closed when neither is set (+ WebhookVerifyMiddleware, same secret)", "verify_signature"),
    RouteAuth("POST", "/webhook/sentry", "api.admin.sentry_webhook", "webhook-signed",
              "per-project HMAC, fails closed; unmapped projects are a no-op", "verify_sentry_signature"),
    RouteAuth("POST", "/webhook/linear", "api.admin.linear_webhook", "webhook-signed",
              "per-team HMAC, fails closed; unmapped teams are a no-op", "verify_linear_signature"),
    RouteAuth("POST", "/webhook/jira", "api.admin.jira_webhook", "webhook-signed",
              "per-project HMAC, fails closed; unmapped projects are a no-op", "verify_jira_signature"),
    RouteAuth("POST", "/webhook/errors", "api.admin.error_webhook", "webhook-signed",
              "X-Squad-Token = a service token with scope webhook/super_admin "
              "(security/admin_credentials); the static ADMIN_WEB_TOKEN only while "
              "SQ_DISABLE_STATIC_ADMIN_TOKEN=off (2026-11-09)", "service_principal"),
    RouteAuth("POST", "/api/github/webhook", "api.github_app.webhook_handler", "webhook-signed",
              "HMAC-SHA256 with GITHUB_APP_WEBHOOK_SECRET (CSRF-exempt: server-to-server); 503 when the "
              "secret is unset (fail closed). "
              "accepts unsigned deliveries (logged loudly; unbinding re-confirmed via the GitHub API)",
              "compare_digest"),
    RouteAuth("POST", "/message", "main.handle_message", "webhook-signed",
              "internal WhatsApp bridge: X-WA-Secret == INTERNAL_WA_SECRET (compare_digest)",
              "env:INTERNAL_WA_SECRET"),
    RouteAuth("POST", "/webhook/grafana/{project_id}", "api.admin.grafana_webhook", "webhook-signed",
              "shared token: Authorization: Bearer / X-Grafana-Token == SQ_GRAFANA_WEBHOOK_TOKEN "
              "(compare_digest); 401 when unset", "verify_grafana_token"),
    # ── in-handler auth ────────────────────────────────────────────────────
    RouteAuth("GET", "/app", "main.app_main", "in-handler-auth",
              "SPA shell: session cookie or admin token, else redirect to /login", "get_session"),
    RouteAuth("GET", "/app/{rest:path}", "main.app_main", "in-handler-auth",
              "SPA shell: session cookie or admin token, else redirect to /login", "get_session"),
    RouteAuth("GET", "/auth/me", "api.auth.get_me", "in-handler-auth",
              "anonymous gets {authenticated:false}; data only for the session's own tenant", "get_current_user"),
    RouteAuth("GET", "/api/internal/wa-auth/{session_id}/{key}", "api.admin.wa_auth_get", "in-handler-auth",
              "internal WhatsApp bridge: X-WA-Secret == INTERNAL_WA_SECRET (compare_digest; 401 when unset)",
              "_require_wa_secret"),
    RouteAuth("PUT", "/api/internal/wa-auth/{session_id}/{key}", "api.admin.wa_auth_set", "in-handler-auth",
              "internal WhatsApp bridge: X-WA-Secret == INTERNAL_WA_SECRET (compare_digest; 401 when unset)",
              "_require_wa_secret"),
    RouteAuth("DELETE", "/api/internal/wa-auth/{session_id}/{key}", "api.admin.wa_auth_delete", "in-handler-auth",
              "internal WhatsApp bridge: X-WA-Secret == INTERNAL_WA_SECRET (compare_digest; 401 when unset)",
              "_require_wa_secret"),
    RouteAuth("POST", "/api/internal/link/phone-status", "api.admin.link_phone_status", "in-handler-auth",
              "internal WhatsApp bridge (Telegram/Slack link OTP pre-check): X-WA-Secret == INTERNAL_WA_SECRET "
              "(compare_digest; 401 when unset)", "_require_wa_secret"),
    RouteAuth("GET", "/api/live/{spec_ref}/events", "api.live_stream.live_events", "in-handler-auth",
              "per-spec HMAC capability token (?t=), compare_digest", "_check_token"),
    RouteAuth("GET", "/api/live/{spec_ref}", "api.live_stream.live_page", "in-handler-auth",
              "per-spec HMAC capability token (?t=), compare_digest", "_check_token"),
    RouteAuth("GET", "/api/goal-run/shot/{run_id}/{name}", "api.goal_run_shots.goal_run_shot",
              "in-handler-auth", "per-screenshot HMAC capability token (?t=), compare_digest",
              "shot_token"),
    RouteAuth("GET", "/api/customer/time-saved", "api.time_saved.customer_time_saved", "in-handler-auth",
              "401 without a session, 403 without a tenant", "_resolve_customer_tenant"),
    RouteAuth("GET", "/api/github/connect", "api.github_oauth.github_connect", "in-handler-auth",
              "401 unless the session has a tenant", "get_session"),
    RouteAuth("GET", "/api/github/install", "api.github_app.install_app", "in-handler-auth",
              "401 unless session/admin token resolves a tenant+user; mints the signed install state",
              "_get_caller_identity"),
    RouteAuth("GET", "/api/github/setup", "api.github_app.setup_callback", "in-handler-auth",
              "GitHub App Setup URL redirect: session required; binds only with the signed single-use "
              "state minted for the same tenant+user, 409 if bound to another tenant, ownership proven "
              "via /user/installations (code) or a fresh-install created_at check",
              "_get_caller_identity"),
    RouteAuth("GET", "/api/github/status", "api.github_app.github_status", "in-handler-auth",
              "anonymous gets connected:false; data only for the caller tenant", "_get_tenant_from_session"),
    RouteAuth("GET", "/api/github/repos", "api.github_app.list_repos", "in-handler-auth",
              "401 unless session/admin token resolves a tenant", "_get_tenant_from_session"),
    RouteAuth("DELETE,POST", "/api/github/disconnect", "api.github_app.disconnect", "in-handler-auth",
              "401 unless session/admin token resolves a tenant; 404 unless installation_id is the "
              "caller tenant's (GET -> 405)", "_get_tenant_from_session"),
    RouteAuth("GET", "/api/github/token", "api.github_app.get_token_for_indexing", "in-handler-auth",
              "401 unless session/admin token resolves a tenant; caller tenant's installation only",
              "_get_tenant_from_session"),
    RouteAuth("GET", "/api/github/installations/health", "api.github_app.installations_health", "in-handler-auth",
              "operator view", "verify_super_admin"),
    RouteAuth("WS", "/ws/logs", "api.ops.ws_logs", "in-handler-auth",
              "super-admin by cookie (session email / admin_token JWT) before accept(); foreign Origin "
              "rejected (CSWSH); no URL token", "ws_is_super_admin"),
    RouteAuth("GET", "/metrics", "main.prometheus_metrics", "in-handler-auth",
              "Prometheus scrape: Authorization: Bearer == SQ_METRICS_TOKEN (compare_digest); 401 when unset",
              "verify_metrics_token"),
]

# ── Known gaps: unauthenticated and SHOULD NOT be. Tolerated, printed. ─────
KNOWN_GAPS: list[RouteAuth] = [
    # (empty) W1 small-items closed grafana webhook, /ws/missions (removed) and /metrics.
]
