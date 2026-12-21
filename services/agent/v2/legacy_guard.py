"""v2/legacy_guard.py — DEPRECATED-write enforcement (2026-04-28 mandate).

Founder rule: only `spec`, `todo`, `milestone` are canonical units.
Every legacy table — v2_task_specs, v2_sprints, features, user_stories,
bugs, tasks — is FROZEN. Reads remain (existing data must still be
viewable in admin / cost panels) but writes raise LegacyDisabledError.

This module exists to make every legacy call site fail loudly with the
same exception type, so a forgotten path can't silently land a row in
a deprecated table. Engineering Law #6 (Fail Loud): never silently
continue when the system enters an invalid state.

Usage in a legacy module:

    from v2.legacy_guard import block_legacy_write
    def create_sprint(...):
        block_legacy_write("v2_sprints", "create_sprint")
        ...

Bypass for a one-shot data migration / read query is via the
LEGACY_READ_ONLY env var — there is intentionally NO write bypass.
"""
from __future__ import annotations

import os
import warnings


class LegacyDisabledError(RuntimeError):
    """Raised when application code tries to write to a deprecated table.

    Carries the table name and the call-site label so the stack trace
    on prod logs points operators directly at the offending module.
    """

    def __init__(self, table: str, call_site: str = ""):
        self.table = table
        self.call_site = call_site
        super().__init__(
            f"Legacy table '{table}' is FROZEN (write blocked). "
            f"call_site={call_site!r}. "
            f"Only spec/todo/milestone tables accept writes. "
            f"See v2/legacy_guard.py."
        )


# Banner emitted once per module import so any legacy module loaded
# at boot is visible in startup logs.
_warned_modules: set[str] = set()


def emit_deprecation_banner(module_name: str, replacement: str = "v2/spec.py") -> None:
    """Quietly mark a module as deprecated. The visible signal is now
    the LegacyDisabledError raised inside `block_legacy_write` — that
    fires only when an actual write is attempted, not on every import.

    Boot-time banners were too noisy: read-only API endpoints
    (admin panel) import legacy modules and that's fine. Idempotent
    per process; suppressed unless DEBUG_LEGACY=true is set.
    """
    if module_name in _warned_modules:
        return
    _warned_modules.add(module_name)
    msg = (
        f"DEPRECATED MODULE: {module_name} — frozen as of 2026-04-28. "
        f"Use {replacement} (spec / todo / milestone). "
        f"Writes via this module raise LegacyDisabledError."
    )
    if (os.getenv("DEBUG_LEGACY", "") or "").strip().lower() == "true":
        print(f"[deprecated] {msg}", flush=True)
    warnings.warn(msg, DeprecationWarning, stacklevel=2)


def block_legacy_write(table: str, call_site: str = "") -> None:
    """Refuse the call. Logs to error_log so the admin Errors panel
    surfaces every blocked write, then raises.

    This is the chokepoint — placing it at the very first line of
    every legacy create/update function means a forgotten code path
    gets caught the moment a customer sends a message that hits it,
    not silently into a deprecated table.
    """
    try:
        import db as _db
        _db.log_error(
            component="legacy_guard",
            error_type="LegacyDisabledError",
            message=f"blocked write to {table}",
            context={"table": table, "call_site": call_site},
        )
    except Exception:
        # Logging is best-effort; never swallow the error.
        pass
    raise LegacyDisabledError(table, call_site)


def legacy_reads_allowed() -> bool:
    """Reads against legacy tables are tolerated by default so the
    admin panel can still render historical sprints / features for
    auditing. Setting LEGACY_READ_ONLY=block in env disables reads
    too — used during the final pre-drop verification step.
    """
    return (os.getenv("LEGACY_READ_ONLY", "") or "").strip().lower() != "block"
