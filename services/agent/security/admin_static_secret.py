"""security/admin_static_secret.py — the static admin token (squad-core).

squad-core reads the token from the environment only — no cloud secret
store. Sources, first non-empty wins:
  * ADMIN_WEB_TOKEN
  * the file named by ADMIN_WEB_TOKEN_FILE (Docker/K8s secrets)
An empty value means "no static token" (every static-token check fails closed).
"""
from __future__ import annotations

import os


def current() -> str:
    tok = (os.getenv("ADMIN_WEB_TOKEN") or "").strip()
    if tok:
        return tok
    path = (os.getenv("ADMIN_WEB_TOKEN_FILE") or "").strip()
    if path:
        try:
            with open(path, encoding="utf-8") as fh:
                return fh.read().strip()
        except OSError as e:
            import logging  # noqa: PLC0415

            logging.getLogger("security.admin_static_secret").warning("ADMIN_WEB_TOKEN_FILE unreadable: %s", type(e).__name__)
            return ""
    return ""


def warm_async() -> None:  # kept for API compatibility; nothing to warm
    return None


# Test / compatibility hooks (the hosted build had a cloud-secret source).
_SOURCE_OVERRIDE: str | None = None


def from_secrets_enabled() -> bool:
    return False


def reset() -> None:
    return None


def status() -> dict:
    return {"source": "file" if os.getenv("ADMIN_WEB_TOKEN_FILE") and not os.getenv("ADMIN_WEB_TOKEN") else "env",
            "configured": bool(current())}
