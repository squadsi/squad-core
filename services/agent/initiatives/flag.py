"""initiatives/flag.py — Projects mode per tenant: off | shadow | on.

Projects is on for every tenant (the rollout flag was retired); a call without a
tenant or user resolves to "off" (nothing tenant-scoped to run).

* off    — nothing in Projects runs; no initiative table is read/written.
* shadow — Projects seams run and LOG but nothing customer-visible changes.
* on     — customer-visible Projects behaviour.
"""
from __future__ import annotations

import os

from observability.logging import get_logger

log = get_logger(__name__)

MODES = ("off", "shadow", "on")


def _norm(raw) -> str:
    v = str(raw or "").strip().lower()
    if v in MODES:
        return v
    # tolerate boolean-ish spellings used elsewhere in the flag store
    if v in ("true", "1", "yes", "enabled"):
        return "on"
    return ""


def mode(tenant_id: str = "", *, user_id: str = "") -> str:
    """Effective Projects mode: "on" for any tenant (or user), "off" without one."""
    return "on" if (tenant_id or user_id) else "off"


def is_off(tenant_id: str = "") -> bool:
    return mode(tenant_id) == "off"


def is_active(tenant_id: str = "") -> bool:
    """shadow OR on — Projects machinery may run (log-only in shadow)."""
    return mode(tenant_id) in ("shadow", "on")


def is_on(tenant_id: str = "") -> bool:
    """Customer-visible Projects behaviour allowed."""
    return mode(tenant_id) == "on"


# ── Phase 1: who may SEE Projects (commands, API, messages) ──────────────
# shadow = the machinery runs and logs, but nothing customer-facing happens
# except for EXPLICITLY opted internal users (env SQ_PROJECTS_OPTIN_USERS, a
# comma list of users.id). The TENANT mode decides first: off → nobody, not
# even an opted user (off = zero behaviour change).
OPTIN_ENV = "SQ_PROJECTS_OPTIN_USERS"
# Same opt-in, but in the feature_flags store (user scope, value "on") — no
# restart and no EB environment-size limit (the EB env block is capped at 4 KB).
OPTIN_FLAG = "SQ_PROJECTS_OPTIN"
_TRUE = ("on", "true", "1", "yes")
_any_cache: dict = {"at": 0.0, "v": False}


def _env_optin() -> set:
    raw = os.getenv(OPTIN_ENV, "") or ""
    return {u.strip() for u in raw.split(",") if u.strip()}


def _flag_optin(user_id: str) -> bool:
    try:
        from flags import service as _flags  # noqa: PLC0415
        return str(_flags.get(OPTIN_FLAG, user_id=user_id, default="") or "").strip().lower() \
            in _TRUE
    except Exception as e:  # flag store down → not opted (fail closed)
        log.debug("projects_optin_flag_read_failed", error=repr(e))
        return False


def opted_in(user_id: str) -> bool:
    if not user_id:
        return False
    return user_id in _env_optin() or _flag_optin(user_id)


def any_opted_in() -> bool:
    """Is ANYONE opted in (env list or a user-scope flag)? Cached 60 s — the
    dispatcher's pre-auth check runs before the user is known."""
    if _env_optin():
        return True
    import time  # noqa: PLC0415
    now = time.monotonic()
    if now - _any_cache["at"] < 60:
        return bool(_any_cache["v"])
    v = False
    try:
        from flags import service as _flags  # noqa: PLC0415
        v = any(r.get("key") == OPTIN_FLAG and str(r.get("value") or "").strip().lower() in _TRUE
                for r in _flags.list_active("user"))
    except Exception as e:  # flag store down → nobody (fail closed)
        log.debug("projects_optin_list_failed", error=repr(e))
    _any_cache.update(at=now, v=v)
    return v


def user_live(tenant_id: str, user_id: str) -> bool:
    """True when this user may see Projects (run the command, call the API,
    receive a Projects message) in this tenant."""
    m = mode(tenant_id)
    if m == "on":
        return True
    if m == "shadow":
        return opted_in(user_id)
    return False


def timeline_on(tenant_id: str, user_id: str = "") -> bool:
    """projects-timeline resolved for a tenant (and user). Never raises."""
    raw = ""
    if tenant_id or user_id:
        try:
            raw = ""
        except Exception as e:  # flag store down → env, never raise
            log.debug("projects_timeline_flag_read_failed", error=repr(e))
            raw = ""
    raw = (raw or "" or ("on" if (tenant_id or user_id) else "off")).strip().lower()
    return raw in _TRUE


def timeline_live(tenant_id: str, user_id: str) -> bool:
    """Projects visible to this user AND the Phase 4 flag on for the tenant."""
    return bool(tenant_id) and user_live(tenant_id, user_id) and timeline_on(tenant_id, user_id)
