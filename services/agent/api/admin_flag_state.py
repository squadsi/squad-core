"""api/admin_flag_state.py — live-flag-state audit (A+++ Pillar 1, Step 0).

The cost levers (executor compaction, lean executor, merged analysis+planning,
retry plan-reuse, discovery compaction) are DB-runtime flags whose CODE
defaults are all OFF — so the repo alone cannot say whether prod is running
them. This endpoint makes "dark vs live" unambiguous: for every known lever it
reports the governing feature_flags rows (flag × scope × tenant × since-when),
the parsed effective state, and whether that differs from the code default.
An undocumented-ON flag is operational debt — one accidental DB reset would
silently revert the fleet's economics — so the audit is the precondition for
every Pillar-1 lock-in PR.

Mounted at /api/admin/flags/state. Read-only; never mutates flags.
"""
from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Depends

import db
from api.admin import verify_super_admin
from observability.logging import get_logger
from observability.metrics import flag_state_levers

log = get_logger("flag_state")

router = APIRouter(prefix="/api/admin/flags", tags=["admin-flags"])

# The cost levers still SHIPPING DARK (code default OFF). A lever leaves this
# table when its default is locked in (2026-07-18 lock-in: executor_compaction,
# merge_analysis_planning, retry_reuse_plan, lean_executor — defaults now True
# at their read sites, flags retained as kill switches). code_default mirrors
# the read site's `is_on(<key>, default=False)` — pinned by
# test_admin_flag_state's source scan (invariant: every key here is read via
# flags.is_on somewhere in the codebase, so this table cannot drift into
# fiction; a locked-in lever must be REMOVED here, not flipped to True).
COST_LEVERS: dict[str, dict[str, Any]] = {
    "discovery_compaction": {
        "code_default": False, "landed": "#191",
        "what": "same compaction for the spec-gen discovery loop",
    },
    "merge_analysis_planning_multiproject": {
        "code_default": False, "landed": "#189",
        "what": "extends the merged loop to multi-project todos (tenant canary)",
    },
    "planning_deescalation": {
        "code_default": False, "landed": "#231",
        "what": "execution-side retries no longer drag planning/analysis up the model ladder",
    },
    "judge_routing_shadow": {
        "code_default": False, "landed": "#232",
        "what": "cheap judge scores every retry escalation (shadow verdicts to pipeline_events)",
    },
}


def _parse_bool(raw: Optional[str]) -> Optional[bool]:
    """Mirror flags.service.is_on truthiness EXACTLY: unknown strings resolve
    to None (caller falls back to code default), not False."""
    if raw is None:
        return None
    norm = str(raw).strip().lower()
    if norm in ("true", "1", "yes", "on"):
        return True
    if norm in ("false", "0", "no", "off"):
        return False
    return None


def _iso(v: Any) -> Optional[str]:
    if v is None:
        return None
    return v.isoformat() if hasattr(v, "isoformat") else str(v)


def build_flag_state_report(
    rows: list[dict[str, Any]],
    tenant_names: dict[str, str],
) -> dict[str, Any]:
    """Pure report builder over active feature_flags rows.

    `rows` is flags.service.list_active() output (key, value, scope, scope_id,
    expires_at, updated_at). `tenant_names` maps tenant_id → display name.
    """
    by_key: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        by_key.setdefault(str(r.get("key") or ""), []).append(r)

    levers: list[dict[str, Any]] = []
    live_count = 0
    tenant_override_count = 0
    for key, meta in COST_LEVERS.items():
        krows = by_key.pop(key, [])
        global_row = next((r for r in krows if r.get("scope") == "global"), None)
        scoped = [r for r in krows if r.get("scope") in ("tenant", "user")]

        effective_global = _parse_bool(global_row.get("value")) if global_row else None
        if effective_global is None:
            effective_global = bool(meta["code_default"])

        overrides = []
        truthy_since: list[Any] = []
        for r in scoped:
            parsed = _parse_bool(r.get("value"))
            overrides.append({
                "scope": r.get("scope"),
                "scope_id": r.get("scope_id"),
                "tenant_name": tenant_names.get(str(r.get("scope_id") or ""))
                if r.get("scope") == "tenant" else None,
                "value": r.get("value"),
                "parsed": parsed,
                "since": _iso(r.get("updated_at")),
                "expires_at": _iso(r.get("expires_at")),
            })
            if parsed:
                truthy_since.append(r.get("updated_at"))
        if global_row and _parse_bool(global_row.get("value")):
            truthy_since.append(global_row.get("updated_at"))

        live_anywhere = effective_global or any(o["parsed"] for o in overrides)
        if live_anywhere:
            live_count += 1
        tenant_override_count += len(overrides)

        levers.append({
            "flag": key,
            "what": meta["what"],
            "landed": meta["landed"],
            "code_default": meta["code_default"],
            "explicitly_set": bool(krows),
            "global_value": global_row.get("value") if global_row else None,
            "global_since": _iso(global_row.get("updated_at")) if global_row else None,
            "effective_global": effective_global,
            "overrides": overrides,
            "live_anywhere": live_anywhere,
            "live_since": _iso(min(truthy_since)) if truthy_since else None,
            "differs_from_code_default": live_anywhere != bool(meta["code_default"]),
            "unparseable": bool(
                (global_row and _parse_bool(global_row.get("value")) is None)
                or any(o["parsed"] is None for o in overrides)
            ),
        })

    from flags.shadow_liveness import is_liveness_key, read_all
    shadow_streams = read_all(rows)
    for stream in ("estimate_shadow", "todo_disjointness"):
        shadow_streams.setdefault(stream, None)  # None = NEVER emitted — loud

    other_flags = [
        {
            "flag": key,
            "rows": [
                {
                    "scope": r.get("scope"),
                    "scope_id": r.get("scope_id"),
                    "tenant_name": tenant_names.get(str(r.get("scope_id") or ""))
                    if r.get("scope") == "tenant" else None,
                    "value": (str(r.get("value") or ""))[:200],
                    "since": _iso(r.get("updated_at")),
                    "expires_at": _iso(r.get("expires_at")),
                }
                for r in krows
            ],
        }
        for key, krows in sorted(by_key.items())
        if not is_liveness_key(key)
    ]

    return {
        "levers": levers,
        "other_flags": other_flags,
        # Stream liveness (2026-07-22): a shadow stream that is ON but shows
        # None here has NEVER emitted — the silent-instrumentation failure
        # mode that burned a 7-day measurement window, made loud.
        "shadow_streams": shadow_streams,
        "summary": {
            "levers_total": len(COST_LEVERS),
            "levers_live": live_count,
            "levers_dark": len(COST_LEVERS) - live_count,
            "lever_scoped_overrides": tenant_override_count,
            "rows_total": len(rows),
        },
    }


def _tenant_names(tenant_ids: list[str]) -> dict[str, str]:
    if not tenant_ids:
        return {}
    try:
        with db.get_cursor() as cur:
            cur.execute(
                "SELECT id, name FROM tenants WHERE id = ANY(%s)",
                (tenant_ids,),
            )
            return {str(r["id"]): r["name"] for r in (cur.fetchall() or [])}
    except Exception as e:  # noqa: BLE001 — names are decoration, never block the audit
        log.warning("flag_state_tenant_names_failed", error=str(e))
        return {}


@router.get("/state", dependencies=[Depends(verify_super_admin)])
def flag_state() -> dict[str, Any]:
    """Snapshot of runtime flag state vs code defaults (flag × tenant ×
    since-when). The Pillar-1 audit read-out: which cost levers are live,
    where, and since when."""
    from flags import service as flag_service

    rows = flag_service.list_active()
    tenant_ids = sorted({
        str(r.get("scope_id") or "")
        for r in rows if r.get("scope") == "tenant" and r.get("scope_id")
    })
    report = build_flag_state_report(rows, _tenant_names(tenant_ids))

    s = report["summary"]
    flag_state_levers.labels(state="live").set(s["levers_live"])
    flag_state_levers.labels(state="dark").set(s["levers_dark"])
    log.info(
        "flag_state_snapshot",
        levers_live=s["levers_live"],
        levers_dark=s["levers_dark"],
        lever_scoped_overrides=s["lever_scoped_overrides"],
        rows_total=s["rows_total"],
        live_flags=[l["flag"] for l in report["levers"] if l["live_anywhere"]],
    )

    return {
        "ok": True,
        "note": (
            "code_default is what a bare deploy runs; live_anywhere=true on a "
            "lever whose code_default is false means prod economics depend on a "
            "DB row — schedule its measurement window + default lock-in PR."
        ),
        **report,
    }


__all__ = ["router", "build_flag_state_report", "COST_LEVERS"]
