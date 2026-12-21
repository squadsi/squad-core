"""
v2/log_mode.py — Tenant Log Mode System

Controls how much detail the user sees during execution.

Modes:
- silent:  Only final result (✅ PR link or ❌ failed)
- normal:  Progress updates + final result (default)
- verbose: Everything — full errors, build logs, agent decisions
- debug:   Maximum detail — includes internal pipeline state

Admin can set per tenant via /logmode command or API.
"""

import db

# Default mode if not set
DEFAULT_MODE = "normal"

# What each mode shows (maps to output_mode for analysis/plan/changes)
MODE_LEVELS = {
    "silent":  0,   # Only final result          → output_mode: executive
    "normal":  1,   # Progress + result           → output_mode: manager
    "verbose": 2,   # Progress + errors + details → output_mode: developer
    "debug":   3,   # Everything                  → output_mode: auditor
}

# Map log_mode → output_mode for analysis depth
LOG_TO_OUTPUT = {
    "silent": "executive",
    "normal": "manager",
    "verbose": "developer",
    "debug": "auditor",
}


def _resolve_tenant(phone_or_tenant: str) -> str:
    """Resolve tenant_id from phone or direct tenant_id."""
    if phone_or_tenant and phone_or_tenant.startswith("tenant_"):
        return phone_or_tenant
    # Try to get from user's projects
    try:
        from identity.resolver import get_user_projects, get_user_tenant_id, load_json
        tid = get_user_tenant_id(phone_or_tenant)
        if tid:
            return tid
        # Fallback: get from first project
        pids = get_user_projects(phone_or_tenant)
        if pids:
            projects = load_json("projects")
            for pid in pids:
                t = projects.get(pid, {}).get("tenant_id")
                if t:
                    return t
    except Exception:
        pass
    return ""


def get_log_mode(tenant_id: str) -> str:
    """Get log mode for a tenant. Returns 'normal' if not set."""
    tid = _resolve_tenant(tenant_id)
    if not tid:
        return DEFAULT_MODE
    try:
        with db.get_cursor() as cur:
            cur.execute("SELECT settings FROM tenants WHERE id = %s", (tid,))
            row = cur.fetchone()
            if row and row.get("settings") and isinstance(row["settings"], dict):
                return row["settings"].get("log_mode", DEFAULT_MODE)
    except Exception:
        pass
    return DEFAULT_MODE


def set_log_mode(tenant_id: str, mode: str) -> bool:
    """Set log mode for a tenant."""
    if mode not in MODE_LEVELS:
        return False
    tid = _resolve_tenant(tenant_id)
    if not tid:
        return False
    try:
        from psycopg2.extras import Json
        with db.get_cursor() as cur:
            cur.execute("""
                UPDATE tenants
                SET settings = COALESCE(settings, '{}'::jsonb) || %s::jsonb
                WHERE id = %s
            """, (Json({"log_mode": mode}), tid))
            return cur.rowcount > 0
    except Exception as e:
        print(f"[log_mode] set error: {e}", flush=True)
        return False


def should_show(tenant_id: str, level: str) -> bool:
    """Check if a message at the given level should be shown to this tenant."""
    mode = get_log_mode(tenant_id)
    return MODE_LEVELS.get(level, 1) <= MODE_LEVELS.get(mode, 1)


def format_error_for_mode(error: str, tenant_id: str) -> str:
    """Format an error message based on log mode."""
    mode = get_log_mode(tenant_id)

    if mode == "silent":
        return "Task failed. Try again or contact support."
    elif mode == "normal":
        # One line summary, no internals
        lines = error.strip().split("\n")
        return lines[0][:200] if lines else "Task failed."
    elif mode == "verbose":
        return error[:1000]
    else:  # debug
        return error[:3000]
