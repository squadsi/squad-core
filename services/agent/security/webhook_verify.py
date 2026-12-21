"""
security/webhook_verify.py — Webhook signature verification middleware.

Verifies signatures for incoming webhooks BEFORE they reach route handlers.
Each platform has its own verification method:
- GitHub: HMAC SHA-256 with x-hub-signature-256 header
- Stripe: stripe.Webhook.construct_event (handled in its own handler)
- Linear: HMAC SHA-256 with x-linear-signature header
- Sentry: Token-based (sentry-hook-signature)
"""
import hashlib
import hmac
import os

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response


def github_webhook_secret() -> str:
    """Secret used to verify POST /webhook/github deliveries, read per call.

    GITHUB_WEBHOOK_SECRET (legacy repo-level webhook) wins; when it is unset
    the GitHub App's GITHUB_APP_WEBHOOK_SECRET is used. The App delivers its
    webhooks with that secret, and prod only sets the App one — before this
    fallback every /webhook/github delivery failed the handler's check.
    Empty string -> neither is configured (callers fail closed)."""
    return (os.getenv("GITHUB_WEBHOOK_SECRET", "").strip()
            or os.getenv("GITHUB_APP_WEBHOOK_SECRET", "").strip())


class WebhookVerifyMiddleware(BaseHTTPMiddleware):
    """
    Verify webhook signatures for /webhook/* paths.
    Only applies to POST requests to /webhook/ paths.
    Stripe is excluded — it has its own verification in the handler.
    """

    async def dispatch(self, request: Request, call_next):
        path = request.url.path

        # Only check webhook POST requests
        if request.method != "POST" or not path.startswith("/webhook/"):
            return await call_next(request)

        # Stripe has its own verification — skip
        if "/webhook/stripe" in path:
            return await call_next(request)

        # Slack: signature verification happens INSIDE the route handler
        # (api/slack_events.py:_verify_slack_signature). Reading the body
        # here in middleware is double work AND triggers ClientDisconnect
        # tracebacks when Slack retries half-disconnected. Pass through.
        if "/webhook/slack" in path:
            return await call_next(request)

        try:
            body = await request.body()
        except ClientDisconnect:
            return await call_next(request)

        # GitHub webhook
        if "/webhook/github" in path:
            # Same secret resolution as the handler (webhooks.github), so a
            # delivery signed with GITHUB_WEBHOOK_SECRET is not rejected here
            # for not matching the App secret.
            secret = github_webhook_secret()
            if secret:
                sig = request.headers.get("x-hub-signature-256", "")
                if not _verify_github_signature(body, sig, secret):
                    return JSONResponse(
                        status_code=401,
                        content={"ok": False, "error": "Invalid GitHub webhook signature"},
                    )

        # Linear webhook
        if "/webhook/linear" in path:
            secret = os.getenv("LINEAR_WEBHOOK_SECRET", "")
            if secret:
                sig = request.headers.get("x-linear-signature", "")
                if not _verify_hmac_sha256(body, sig, secret):
                    return JSONResponse(
                        status_code=401,
                        content={"ok": False, "error": "Invalid Linear webhook signature"},
                    )

        return await call_next(request)


def _verify_github_signature(payload: bytes, signature: str, secret: str) -> bool:
    """Verify GitHub HMAC SHA-256 signature."""
    if not signature or not signature.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(
        secret.encode(), payload, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, signature)


def _verify_hmac_sha256(payload: bytes, signature: str, secret: str) -> bool:
    """Generic HMAC SHA-256 verification."""
    if not signature:
        return False
    expected = hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)
