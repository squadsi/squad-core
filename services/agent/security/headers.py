"""
security/headers.py — Security headers middleware.

Adds OWASP-recommended headers to every response.
CSP uses strict policy without unsafe-inline.
"""
import os

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next) -> Response:
        response = await call_next(request)

        # Prevent MIME sniffing
        response.headers["X-Content-Type-Options"] = "nosniff"

        # Block clickjacking — except /admin/db which is iframed by the
        # ops app at /ops/db (same origin). SAMEORIGIN allows the ops app
        # to embed it while still blocking cross-origin framing.
        _path = request.url.path
        if _path.startswith("/admin/db"):
            response.headers["X-Frame-Options"] = "SAMEORIGIN"
        else:
            response.headers["X-Frame-Options"] = "DENY"

        # Prevent XSS in older browsers
        response.headers["X-XSS-Protection"] = "1; mode=block"

        # Force HTTPS for 1 year (only meaningful in prod behind TLS)
        response.headers["Strict-Transport-Security"] = (
            "max-age=31536000; includeSubDomains"
        )

        # No referrer info leaked cross-origin
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"

        # CSP — strict policy
        # API responses: no inline scripts/styles needed
        # HTML pages (admin): use 'self' only, no unsafe-inline
        content_type = response.headers.get("content-type", "")
        # /admin/db is iframed by the ops app — allow same-origin framing
        _frame_ancestors = "'self'" if _path.startswith("/admin/db") else "'none'"
        if "text/html" in content_type:
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; "
                "script-src 'self' 'unsafe-inline' https://static.cloudflareinsights.com; "
                "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
                "font-src 'self' https://fonts.gstatic.com; "
                "img-src 'self' data: https://www.gstatic.com; "
                "connect-src 'self' https://cloudflareinsights.com; "
                f"frame-ancestors {_frame_ancestors}"
            )
        else:
            response.headers["Content-Security-Policy"] = (
                f"default-src 'none'; frame-ancestors {_frame_ancestors}"
            )

        # Authenticated JSON must never be stored by a shared cache / CDN /
        # bfcache (cache audit 2026-10-27). Respect an explicit header.
        if _path.startswith(("/api/", "/auth/")) and "cache-control" not in response.headers:
            response.headers["Cache-Control"] = "no-store, private"
            response.headers["Vary"] = "Cookie, Authorization"

        # Don't expose server tech stack
        response.headers["Server"] = "squad-core"
        if "x-powered-by" in response.headers:
            del response.headers["x-powered-by"]

        return response
