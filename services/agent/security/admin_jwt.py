"""
security/admin_jwt.py — Time-limited JWT sessions for the admin panel.

Flow:
  1. Client sends ADMIN_WEB_TOKEN to POST /api/auth/admin-token
  2. Server returns a signed JWT (1h expiry)
  3. Client sends JWT as Bearer token or x-admin-token header
  4. verify_admin_token() accepts both static token AND valid JWT

JWT secret: ADMIN_JWT_SECRET env var (REQUIRED — no fallback).
"""
from __future__ import annotations

import datetime
import os

import jwt

_ALGORITHM = "HS256"
_EXPIRES_IN = int(os.getenv("ADMIN_JWT_EXPIRES_SECONDS", str(3600)))  # 1h default


def _secret() -> str:
    secret = os.getenv("ADMIN_JWT_SECRET")
    if not secret:
        # Secure default: do NOT fall back to ADMIN_WEB_TOKEN. Signing admin
        # JWTs with the same value as the static admin token means leaking
        # one compromises both. Require a distinct secret.
        # SQ_ALLOW_INSECURE_ADMIN_JWT=true restores the old fallback for
        # local-only dev.
        fallback = os.getenv("ADMIN_WEB_TOKEN", "")
        if fallback and os.getenv("SQ_ALLOW_INSECURE_ADMIN_JWT", "").lower() in ("1", "true", "yes"):
            print("[security] WARNING: ADMIN_JWT_SECRET not set — using ADMIN_WEB_TOKEN (INSECURE dev fallback).")
            return fallback
        raise RuntimeError(
            "ADMIN_JWT_SECRET is not configured. Set it in .env "
            "(must be distinct from ADMIN_WEB_TOKEN)."
        )
    return secret


def issue_admin_token(sub: str = "admin") -> str:
    """Issue a signed JWT for the admin panel. Valid for ADMIN_JWT_EXPIRES_SECONDS."""
    now = datetime.datetime.now(datetime.timezone.utc)
    payload = {
        "sub": sub,
        "role": "admin",
        "iat": now,
        "exp": now + datetime.timedelta(seconds=_EXPIRES_IN),
    }
    return jwt.encode(payload, _secret(), algorithm=_ALGORITHM)


def verify_admin_jwt(token: str) -> dict | None:
    """
    Verify a JWT admin token.
    Returns the decoded payload on success, None on any failure.
    """
    try:
        return jwt.decode(token, _secret(), algorithms=[_ALGORITHM])
    except jwt.ExpiredSignatureError:
        return None
    except jwt.InvalidTokenError:
        return None


def token_ttl_seconds() -> int:
    return _EXPIRES_IN
