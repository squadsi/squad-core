"""
security/rate_limiter.py — Per-IP and per-token API rate limiting.

Uses Redis when available, falls back to in-memory.

Default limits:
  - Unauthenticated:  30 req/min per IP
  - Authenticated:   120 req/min per token
  - Webhook paths:   200 req/min per IP (webhooks can burst)
"""
from __future__ import annotations

import os
import time
from collections import defaultdict

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

# ── Limits ────────────────────────────────────────────────────────────
_WINDOW = 60  # seconds

_LIMITS = {
    "unauth":   int(os.getenv("RATE_LIMIT_UNAUTH",   "30")),
    "auth":     int(os.getenv("RATE_LIMIT_AUTH",     "120")),
    "webhook":  int(os.getenv("RATE_LIMIT_WEBHOOK",  "200")),
}

# Paths exempt from rate limiting
_EXEMPT = {"/health", "/ready", "/metrics"}

# Webhook prefix — higher limit
_WEBHOOK_PREFIX = "/webhook"

# ── In-memory fallback ────────────────────────────────────────────────
_mem_counts: dict[str, list[float]] = defaultdict(list)

_redis_client = None

def _get_redis():
    global _redis_client
    if _redis_client is None:
        try:
            import redis as _redis
            url = os.getenv("REDIS_URL", "redis://localhost:6379/0")
            _redis_client = _redis.from_url(url, socket_connect_timeout=1, socket_timeout=1)
            _redis_client.ping()
        except Exception:
            _redis_client = False   # mark as unavailable
    return _redis_client if _redis_client else None


def _check_redis(key: str, limit: int, window: int) -> tuple[bool, int]:
    """Returns (allowed, remaining). Uses Redis sliding window."""
    r = _get_redis()
    if not r:
        return None, None
    try:
        pipe = r.pipeline()
        now = time.time()
        pipe.zremrangebyscore(key, 0, now - window)
        pipe.zadd(key, {str(now): now})
        pipe.zcard(key)
        pipe.expire(key, window + 1)
        _, _, count, _ = pipe.execute()
        remaining = max(0, limit - count)
        return count <= limit, remaining
    except Exception:
        return None, None


def _check_memory(key: str, limit: int, window: int) -> tuple[bool, int]:
    """In-memory sliding window fallback."""
    now = time.time()
    cutoff = now - window
    times = [t for t in _mem_counts[key] if t > cutoff]
    times.append(now)
    _mem_counts[key] = times
    count = len(times)
    return count <= limit, max(0, limit - count)


def _client_id(request: Request, tier: str) -> str:
    """Per-request identity used as the rate-limit key.

    Bug 2026-05-17: the previous implementation used
    `request.client.host` (the ALB's internal IP) plus a token_hint
    that was only non-empty when the caller sent x-admin-token. The
    customer dashboard sends a session cookie (not x-admin-token),
    so the key was `rl:auth:<ALB-IP>:` — IDENTICAL for every
    authenticated browser request from anywhere. One screen polling
    /events + /status at 2 req/s alone burned the 120/min budget,
    and any other admin/customer activity flipped users into 429.

    New resolution (highest specificity first):
      1. Session cookie hash    — one bucket per logged-in browser
      2. Admin token hint        — one bucket per service token
      3. CF-Connecting-IP        — Cloudflare's real-client header
      4. X-Forwarded-For (last)  — ALB-appended client IP
      5. request.client.host     — last-resort ALB peer
    """
    # 1. Session cookie → per-user bucket.
    sess = request.cookies.get("session") or ""
    if sess:
        # Hash to avoid leaking session tokens into Redis keys / log
        # output. Truncate to keep key length sane.
        import hashlib
        h = hashlib.sha256(sess.encode("utf-8", errors="replace")).hexdigest()[:16]
        return f"sess:{h}"

    # 2. Admin token (service-to-service callers — agents, CI, internal).
    tok = request.headers.get("x-admin-token") or request.cookies.get("admin_token") or ""
    if tok:
        return f"tok:{tok[:16]}"

    # 3. Cloudflare client IP (proxy through Cloudflare sets this).
    cf_ip = (request.headers.get("cf-connecting-ip") or "").strip()
    if cf_ip:
        return f"ip:{cf_ip}"

    # 4. ALB-appended X-Forwarded-For (LAST entry is the real client as
    # ALB observed it; entries to the left can be spoofed by the client).
    xff = (request.headers.get("x-forwarded-for") or "").strip()
    if xff:
        last = xff.rsplit(",", 1)[-1].strip()
        if last:
            return f"ip:{last}"

    # 5. Direct peer (just the ALB itself when traffic comes through it).
    peer = request.client.host if request.client else "unknown"
    return f"ip:{peer}"


class APIRateLimitMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next) -> Response:
        path = request.url.path

        if path in _EXEMPT:
            return await call_next(request)

        # Determine limit tier
        if path.startswith(_WEBHOOK_PREFIX):
            tier = "webhook"
        elif request.headers.get("x-admin-token") or request.cookies.get("admin_token") or request.cookies.get("session"):
            tier = "auth"
        else:
            tier = "unauth"

        limit = _LIMITS[tier]
        key = f"rl:{tier}:{_client_id(request, tier)}"

        allowed, remaining = _check_redis(key, limit, _WINDOW)
        if allowed is None:
            allowed, remaining = _check_memory(key, limit, _WINDOW)

        if not allowed:
            return JSONResponse(
                status_code=429,
                content={"detail": "Rate limit exceeded. Try again in a minute."},
                headers={
                    "Retry-After": str(_WINDOW),
                    "X-RateLimit-Limit": str(limit),
                    "X-RateLimit-Remaining": "0",
                },
            )

        response = await call_next(request)
        response.headers["X-RateLimit-Limit"] = str(limit)
        response.headers["X-RateLimit-Remaining"] = str(remaining)
        return response
