"""entitlements.py — plan limits hook (squad-core: unlimited).

squad-core is self-hosted: there are no plans, quotas, PR credits or
payments. Every check allows. The functions keep the call shape the engine
uses so a commercial distribution can plug real metering in (install a
module and point SQ_ENTITLEMENTS_MODULE at it; it must expose the same
names).
"""
from __future__ import annotations

import importlib
import os
from dataclasses import dataclass
from typing import Any, Iterable, Optional


@dataclass(frozen=True)
class Decision:
    allowed: bool = True
    message: str = ""
    limit: int = -1
    used: int = 0
    plan: str = "self_hosted"
    axis: str = ""


class EntitlementError(ValueError):
    """Raised by a metering plugin when a limit is hit."""

    def __init__(self, message: str = "", *, axis: str = "", limit: Any = None, **_kw):
        super().__init__(message)
        self.axis = axis
        self.limit = limit


def _plugin():
    name = (os.getenv("SQ_ENTITLEMENTS_MODULE") or "").strip()
    return importlib.import_module(name) if name else None


def check(tenant_id: str, axis: str, *, adding: int = 1, plan_key: Optional[str] = None, **kw) -> Decision:
    """Plan-limit decision for one axis. Core: always allowed (limit -1 = unlimited)."""
    p = _plugin()
    if p is not None:
        return p.check(tenant_id, axis, adding=adding, plan_key=plan_key, **kw)
    return Decision(allowed=True, axis=axis)


def check_command(plan_key: str, command: str) -> tuple[bool, str]:
    return True, ""


def check_project_limit(plan_key: str, current_projects: int) -> tuple[bool, str]:
    return True, ""


def check_workspace_limit(plan_key: str, current_workspaces: int) -> tuple[bool, str]:
    return True, ""


# ── per-run metering (no-op in core) ────────────────────────────────────

def billing_gate(tenant_id: str, pr_meta: Optional[dict] = None, task_id: str = "",
                 project_id: str = "") -> tuple[bool, str, dict]:
    p = _plugin()
    if p is not None and hasattr(p, "billing_gate"):
        return p.billing_gate(tenant_id, pr_meta=pr_meta, task_id=task_id, project_id=project_id)
    return True, "", {}


def reservation_scope(fn):
    p = _plugin()
    if p is not None and hasattr(p, "reservation_scope"):
        return p.reservation_scope(fn)
    return fn


def settle_shipped_pr(**kw) -> None:
    p = _plugin()
    if p is not None and hasattr(p, "settle_shipped_pr"):
        p.settle_shipped_pr(**kw)


def settle_pipeline_pr(**kw) -> None:
    p = _plugin()
    if p is not None and hasattr(p, "settle_pipeline_pr"):
        p.settle_pipeline_pr(**kw)


def available_prs(tenant_id: str) -> dict:
    return {"unlimited": True}


def size_for_plan(todos: Iterable[dict], spec: Optional[dict] = None) -> dict:
    return {}


def card_line(sz: dict, *, left: Optional[int] = None, comped: bool = False, **_kw) -> str:
    return ""


def guard_user(data: dict) -> None:
    """Seat-cap backstop hook (no limit in core)."""
    return None


def guard_project(data: dict, project_id: str | None = None) -> None:
    """Codebase-cap backstop hook (no limit in core)."""
    return None


def on_spec_state(spec_id: str, state: str) -> None:
    return None


def reserve_at_approval(tenant_id: str, spec: dict, scoped=None) -> str | None:
    """Return a user message when the plan blocks approval; never in core."""
    return None

