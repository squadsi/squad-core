"""GitHub App installation permissions — what the Squad App may do HERE.

The contract check is information only: Squad posts the
`squadcode/contract-compliance` commit status (`statuses: write`) and, for an
UNKNOWN verdict, a neutral Check Run (`checks: write`). It never touches a
customer's branch protection or merge rules (owner decision 2026-10-22), so the
App does not request `administration`.

This module caches the `permissions` map GitHub returns with every
installation token (POST /app/installations/{id}/access_tokens) — keyed by
installation id and by a token fingerprint, so callers holding only a token can
ask (check_runs: skip the Check Run when `checks` is not writable).
See docs/ops/github-app-permissions.md. Never raises.
"""
from __future__ import annotations

import hashlib
import time
from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.github_app_permissions")

_CACHE_TTL = 3600
_MAX = 512
_by_install: dict[int, tuple[dict, float]] = {}
_by_token: dict[str, dict] = {}


def _fp(token: str) -> str:
    return hashlib.sha256((token or "").encode()).hexdigest()[:16]


def remember(installation_id, permissions, token: str = "") -> None:
    """Hook for api/github_app.get_installation_token: cache the permission map
    of a freshly minted installation token. Never raises."""
    try:
        if not isinstance(permissions, dict):
            return
        perms = {str(k): str(v) for k, v in permissions.items()}
        if installation_id:
            _by_install[int(installation_id)] = (perms, time.time())
        if token:
            if len(_by_token) >= _MAX:
                _by_token.pop(next(iter(_by_token)))
            _by_token[_fp(token)] = perms
    except Exception as e:  # noqa: BLE001
        _log.debug("app_permissions.remember_failed", error=str(e)[:120])


def for_token(token: str) -> Optional[dict]:
    """Permission map of the installation that minted `token`; None = unknown
    (a PAT, or a token minted by another process)."""
    return _by_token.get(_fp(token)) if token else None


def for_installation(installation_id) -> Optional[dict]:
    try:
        hit = _by_install.get(int(installation_id))
    except (TypeError, ValueError):
        _log.debug("app_permissions.bad_installation_id")
        return None
    if hit and time.time() - hit[1] < _CACHE_TTL:
        return hit[0]
    return None


async def fetch_installation_permissions(installation_id) -> Optional[dict]:
    """GET /app/installations/{id} (as the App, read-only) → permissions; cached 1h."""
    cached = for_installation(installation_id)
    if cached is not None:
        return cached
    try:
        from api.github_app import _fetch_installation  # noqa: PLC0415
        inst = await _fetch_installation(int(installation_id))
        perms = inst.get("permissions") if isinstance(inst, dict) else None
        remember(installation_id, perms)
        return for_installation(installation_id)
    except Exception as e:  # noqa: BLE001
        _log.warning("app_permissions.fetch_failed", installation=str(installation_id), error=str(e)[:160])
        return None


def level(perms: Optional[dict], name: str) -> Optional[str]:
    """'write' | 'read' | 'none' for a known map, None when unknown."""
    if not isinstance(perms, dict):
        return None
    return str(perms.get(name) or "none")


def can_write(perms: Optional[dict], name: str) -> Optional[bool]:
    """True/False when known, None when the permission map is unknown."""
    lv = level(perms, name)
    return None if lv is None else lv in ("write", "admin")


def normalize_repo(raw) -> str:
    """'https://github.com/O/r.git' | 'git@github.com:O/r' | {'url': ...} → 'o/r'."""
    if isinstance(raw, dict):
        raw = raw.get("url") or raw.get("full_name") or ""
    s = str(raw or "").strip()
    if s.startswith("git@github.com:"):
        s = s[len("git@github.com:"):]
    elif "github.com/" in s:
        s = s.split("github.com/", 1)[1]
    if s.endswith(".git"):
        s = s[:-4]
    return s.strip("/").lower()


__all__ = ["can_write", "fetch_installation_permissions", "for_installation", "for_token", "level",
           "normalize_repo", "remember"]
