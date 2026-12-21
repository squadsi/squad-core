"""Customer-controlled preflight build toggle.

Resolution rule (highest precedence first):
  1. projects.settings.preflight_enabled — explicit per-project override
  2. tenants.settings.preflight_enabled  — workspace default
  3. True                                — safe default (existing behavior)

When `False`, the finalize pipeline skips `_lheavy_run_preflight` and goes
straight to push + PR. The customer takes responsibility for build
correctness. When `True` or absent, behavior is unchanged.

The resolver is called once per project per spec at finalize, so a plain
DB read is fine — no caching layer.
"""
from __future__ import annotations

from typing import Any


def is_preflight_enabled(*, project: dict[str, Any] | None, tenant_id: str) -> bool:
    p_set = (project or {}).get("settings") or {}
    p_val = p_set.get("preflight_enabled")
    if isinstance(p_val, bool):
        return p_val

    if tenant_id:
        try:
            import db  # noqa: PLC0415
            with db.get_cursor() as cur:
                cur.execute("SELECT settings FROM tenants WHERE id = %s", (tenant_id,))
                row = cur.fetchone()
                t_set = (row.get("settings") if row else {}) or {}
                t_val = t_set.get("preflight_enabled")
                if isinstance(t_val, bool):
                    return t_val
        except Exception:
            pass

    return True
