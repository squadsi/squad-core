"""
security/csrf.py — CSRF protection for state-changing endpoints.

Strategy (POST/PUT/DELETE/PATCH only):
- Exempt paths (webhooks, health) pass — they carry their own signatures.
- Header-authenticated clients pass: `x-admin-token` (CLI / services) and
  `x-wa-secret` (internal bridges). A browser can't attach these cross-site
  without a CORS preflight the agent would refuse, so they aren't CSRF-able.
- Everything else — notably requests authenticated only by the HttpOnly
  `session` / `admin_token` cookies — must prove it comes from our own UI:
    1. `Origin` is same-origin with the request (Host / X-Forwarded-Host) or
       in the CORS allowlist; a mismatching Origin is always blocked; or
    2. no Origin but a `Referer` that passes the same check; or
    3. no Origin/Referer but the `X-Requested-With` custom header the
       frontends send (forces a CORS preflight cross-origin).
  Otherwise → 403 CSRF_BLOCKED.

W1 security (2026-10-20): previously the mere presence of a `session` or
`admin_token` cookie bypassed every check — i.e. exactly the requests CSRF
targets were unprotected (SameSite=Lax still lets same-SITE sibling
subdomains send them). Cookie-auth mutations now require the Origin check.
"""
import os
from urllib.parse import urlsplit

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from observability.logging import get_logger

_log = get_logger(__name__)

# Methods that change state
UNSAFE_METHODS = {"POST", "PUT", "DELETE", "PATCH"}

# Paths exempt from CSRF (webhooks receive external POSTs).
# `/api/slack/` is the slash-command webhook — Slack POSTs server-to-
# server with no Origin header, so CSRF would reject every request.
# The X-Slack-Signature HMAC verified inside commands/adapters/slack.py
# is the actual auth gate for that path.
# `/api/ops/` is the deploy / spec lifecycle webhook from GitHub
# Actions / EventBridge. The X-Ops-Token header (matched against
# ops-webhook-token env var inside api/ops_internal.py) is the auth
# gate; CSRF doesn't apply to non-browser callers.
CSRF_EXEMPT = {"/webhook/", "/api/wa/", "/api/slack/", "/api/ops/", "/health", "/ready"}

# Exact paths exempt from CSRF. `/api/github/webhook` is the GitHub App's
# webhook URL: GitHub POSTs server-to-server with no Origin/Referer, so the
# check below rejected every delivery with 403 (prod nginx, 2026-10-20: 87/87
# deliveries 403 in a 2h window). It is HMAC-SHA256 signed and verified in
# api/github_app.py webhook_handler (fails closed when the secret is unset).
CSRF_EXEMPT_EXACT = {"/api/github/webhook"}

# Custom header the SquadCode frontends attach to every API call. Only used as
# a fallback when the browser sent neither Origin nor Referer.
CSRF_HEADER = "x-requested-with"


def _blocked(reason: str) -> JSONResponse:
    return JSONResponse(
        status_code=403,
        content={"ok": False, "error": f"CSRF: {reason}", "code": "CSRF_BLOCKED"},
    )


def _origin_of(url: str) -> str:
    """scheme://host[:port] of a URL ('' if unparsable)."""
    try:
        parts = urlsplit(url)
    except ValueError as exc:
        # Malformed Referer (e.g. bad IPv6 brackets) → treated as untrusted.
        _log.warning("csrf.unparsable_url", error=str(exc))
        return ""
    if not parts.scheme or not parts.netloc:
        return ""
    return f"{parts.scheme}://{parts.netloc}".lower()


def _request_hosts(request: Request) -> set[str]:
    """Host names (with port, lower-case) this request was addressed to."""
    hosts = set()
    for h in (request.headers.get("host", ""), request.headers.get("x-forwarded-host", "")):
        for part in h.split(","):
            part = part.strip().lower()
            if part:
                hosts.add(part)
    return hosts


def _is_trusted_origin(origin: str, request: Request) -> bool:
    origin = origin.rstrip("/").lower()
    if not origin or origin == "null":
        return False
    if any(origin == a.rstrip("/").lower() for a in _get_allowed_origins()):
        return True
    # Same-origin: the browser's Origin host equals the Host the request was
    # sent to (nginx forwards `Host $host`). Scheme is not compared because
    # TLS terminates at the load balancer.
    netloc = urlsplit(origin).netloc
    return bool(netloc) and netloc in _request_hosts(request)


class CSRFMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if request.method not in UNSAFE_METHODS:
            return await call_next(request)

        path = request.url.path

        # Exempt paths (webhooks, health checks)
        if path in CSRF_EXEMPT_EXACT or any(path.startswith(p) for p in CSRF_EXEMPT):
            return await call_next(request)

        # Header-authenticated API clients (CLI, services) — not CSRF-able:
        # browsers can't add these headers cross-site without CORS approval.
        if request.headers.get("x-admin-token"):
            return await call_next(request)

        # Internal services send x-wa-secret (WhatsApp, Slack bridges)
        if request.headers.get("x-wa-secret"):
            return await call_next(request)

        # Browser / cookie-authenticated requests: prove same-origin.
        origin = request.headers.get("origin", "")
        if origin:
            if _is_trusted_origin(origin, request):
                return await call_next(request)
            return _blocked("origin not allowed")

        referer = request.headers.get("referer", "")
        if referer:
            if _is_trusted_origin(_origin_of(referer), request):
                return await call_next(request)
            return _blocked("referer not allowed")

        # Neither Origin nor Referer (privacy proxies / no-referrer policies):
        # accept the frontends' custom header, which a cross-site page cannot
        # set without a CORS preflight.
        if request.headers.get(CSRF_HEADER):
            return await call_next(request)

        return _blocked("missing origin")


def _get_allowed_origins() -> list[str]:
    """Get allowed origins from CORS config."""
    raw = os.getenv("CORS_ORIGINS", "*")
    if raw == "*":
        # In dev, allow common localhost origins
        return [
            "http://localhost:3001",
            "http://localhost:3002",
            "http://localhost:8000",
            "http://127.0.0.1:3001",
            "http://127.0.0.1:8000",
        ]
    return [o.strip() for o in raw.split(",") if o.strip()]
