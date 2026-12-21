"""security/tenant_settings.py — S1 follow-up: PUT /api/settings/tenant.

Before: the handler merged ANY JSON body into tenants.settings. That let a
tenant session write operator-only keys the backend trusts, e.g.
`features` (v2/feature_flags.py per-tenant flag overrides),
`engine_version` (operator engine pinning) or `prompt_variants` (a
filename read from PROMPTS_DIR by v2/prompts — a path-traversal primitive).

Now: only the keys the customer portal's Settings page writes are accepted,
each with a type/range check; unknown keys → 422 (nothing is written);
`null` removes a key (back to the default). Every accepted change is
written to audit_log (old → new values; these are non-secret settings).
Role: the route's verify_admin_token already requires a tenant-ADMIN session
(security/admin_roles.py); this module additionally refuses to guess a
tenant for token callers (the old get_tenant_id_required fallback picked an
arbitrary tenant for ADMIN_WEB_TOKEN callers): they must pass ?tenant_id=.

(default "on"). "off" = legacy merge-anything
(still audited).
"""
from __future__ import annotations

from typing import Any

from fastapi import HTTPException, Request

from observability.logging import get_logger

_log = get_logger("security.tenant_settings")

_LOG_MODES = ("silent", "normal", "verbose", "debug")
_EXEC_MODES = ("collaborative", "auto_pilot")

# key -> (kind, constraint). Mirrors apps/customer/src/app/settings/page.tsx
# and the project page (preflight_enabled read-only there).
SCHEMA: dict[str, tuple[str, Any]] = {
    "log_mode": ("enum", _LOG_MODES),
    "notify_progress": ("bool", None),
    "notify_ci": ("bool", None),
    "notify_roi": ("bool", None),
    "preflight_enabled": ("bool", None),
    "max_retries": ("int", (1, 10)),
    "auto_confirm": ("bool", None),
    "execution_mode": ("enum", _EXEC_MODES),
    "reveal_reviewer_identity": ("bool", None),
    "cross_project_approval_threshold": ("int", (1, 99)),
    "ci_enabled": ("bool", None),
    # 2026-11-03 (Alex): «🔬 إعادة إنتاج المشكلة» — NOT stored in tenants.settings: it writes the
    # tenant's runtime_diag feature flag (v2/repro_setting.py); prior_attempts is never touched
    "runtime_repro": ("bool", None),
}
VIRTUAL = ("runtime_repro",)
MAX_KEYS = len(SCHEMA)


def validate(body: Any) -> tuple[dict, list[str]]:
    """Return (patch, removed_keys) or raise HTTPException(422)."""
    if not isinstance(body, dict) or not body:
        raise HTTPException(status_code=422, detail="body must be a non-empty JSON object")
    if len(body) > MAX_KEYS:
        raise HTTPException(status_code=422, detail="too many keys")
    unknown = sorted(k for k in body if k not in SCHEMA)
    if unknown:
        raise HTTPException(status_code=422, detail={"error": "unknown setting(s)", "keys": unknown[:20],
                                                     "allowed": sorted(SCHEMA)})
    patch: dict = {}
    removed: list[str] = []
    errors: list[str] = []
    for k, v in body.items():
        kind, c = SCHEMA[k]
        if v is None:
            removed.append(k)
        elif kind == "bool" and isinstance(v, bool):
            patch[k] = v
        elif kind == "enum" and isinstance(v, str) and v in c:
            patch[k] = v
        elif kind == "int" and isinstance(v, int) and not isinstance(v, bool) and c[0] <= v <= c[1]:
            patch[k] = v
        else:
            want = {"bool": "true/false", "enum": f"one of {list(c or ())}",
                    "int": f"integer {c[0]}..{c[1]}" if c else "integer"}[kind]
            errors.append(f"{k}: expected {want}")
    if errors:
        raise HTTPException(status_code=422, detail={"error": "invalid value(s)", "fields": errors})
    return patch, removed


def _resolve_tenant(request: Request) -> tuple[str, str]:
    """(tenant_id, actor). Session callers write their own tenant; platform
    token callers must name the tenant explicitly."""
    from api.admin import get_tenant_id_from_session

    tid = get_tenant_id_from_session(request)
    actor = "admin-token"
    if tid:
        try:
            from api.auth import get_session
            s = get_session(request.cookies.get("session") or "") or {}
            actor = s.get("email") or s.get("user_id") or "session"
        except Exception as e:
            _log.warning("tenant_settings.actor_lookup_failed", error=type(e).__name__)
            actor = "session"
        return tid, actor
    tid = (request.query_params.get("tenant_id") or "").strip()
    if not tid:
        raise HTTPException(status_code=400, detail="tenant_id query parameter required for token callers")
    return tid, actor


async def update_tenant_settings(request: Request) -> dict:
    from psycopg2.extras import Json

    import db

    tenant_id, actor = _resolve_tenant(request)
    body = await request.json()
    patch, removed = validate(body)
    repro = patch.pop("runtime_repro", None) if isinstance(patch, dict) else None
    removed = [k for k in removed if k not in VIRTUAL]
    if repro is not None:
        from v2 import repro_setting
        repro_setting.set_on(tenant_id, bool(repro), actor=actor, channel="portal")
    with db.get_cursor() as cur:
        cur.execute("SELECT settings FROM tenants WHERE id = %s", (tenant_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Tenant not found")
        old = row.get("settings") or {}
        cur.execute(
            """UPDATE tenants
               SET settings = (COALESCE(settings, '{}'::jsonb) || %s::jsonb) - %s::text[]
               WHERE id = %s RETURNING settings""",
            (Json(patch), list(removed), tenant_id),
        )
        new = cur.fetchone()["settings"] or {}
    changes = {k: {"old": old.get(k), "new": new.get(k)}
               for k in sorted(set(patch) | set(removed)) if old.get(k) != new.get(k)}
    try:
        from audit.logger import log as audit_log
        audit_log("tenant_settings_update", actor=actor, target=tenant_id,
                  details={"changes": changes, "strict": True}, channel="portal")
    except Exception as e:
        _log.warning("tenant_settings.audit_failed", error=type(e).__name__)
    _log.info("tenant_settings.updated", tenant=tenant_id[:24], keys=sorted(changes))
    return with_virtual(tenant_id, new)


def with_virtual(tenant_id: str, settings: dict) -> dict:
    """The settings the portal shows + the live state of the virtual keys (runtime_repro)."""
    out = dict(settings or {})
    try:
        from v2 import repro_setting
        st = repro_setting.state(tenant_id)
        out["runtime_repro"] = bool(st.get("on"))
        out["runtime_repro_locked"] = bool(st.get("env_off"))
    except Exception as e:
        _log.warning("tenant_settings.virtual_failed", error=type(e).__name__)
    return out
