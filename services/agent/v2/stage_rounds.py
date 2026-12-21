"""v2/stage_rounds.py — ops-tunable per-stage agentic round caps.

Every pipeline stage runs an agentic loop bounded by a max-round cap.
Historically each cap was an ``os.getenv(...)`` constant read ONCE at
module import, so retuning any of them meant a redeploy. This module
centralises the caps behind the runtime feature-flag store so an operator
can retune ANY stage LIVE from ops (see ``/api/ops/stage-rounds`` +
``/api/ops/flags/set``) and every call reads the current value.

Contract that makes this safe to ship:
  - Flag key per stage:  ``max_rounds:<stage>``  (global scope, or per-tenant).
  - DEFAULTS below are the EXACT pre-existing constants. With no flag set,
    ``get(stage) == the historical value`` → a deploy changes NOTHING.
  - Values are clamped to BOUNDS so an ops fat-finger cannot set 0 (a
    stage that never runs) or a runaway 100000.
  - Never raises: any flag-store hiccup falls back to the default.

Wiring map (stage → the knob it replaces):
  planning       → v2/agents/unified.py  run_unified_analysis (was 14)
  analysis       → v2/agents/unified.py  run_unified_analysis (was 20)
  execution      → claude_runner.py      MAX_TOOL_ROUNDS       (was 40)
  discovery      → v2/agents/discovery   MAX_ROUNDS            (was 100)
  deep_analysis  → v2/agents/deep_analysis MAX_ROUNDS          (was 150)
  diagnosis      → v2/agents/diagnosis   MAX_ROUNDS            (was 14)
  ask            → v2/agents/qa          MAX_ROUNDS            (was 120)
  feature_design → v2/feature_design     SQ_FEATURE_MAX_ROUNDS (was 8)
  clarification  → clarification/gate    (already flag-driven: key
                   ``clarification_max_rounds``; surfaced here read-only).
"""
from __future__ import annotations

import os
from typing import Optional

# stage → historical default cap (== the constant it replaces)
DEFAULTS: dict[str, int] = {
    "planning":       14,
    "analysis":       20,
    "execution":      40,
    "discovery":      100,
    "deep_analysis":  150,
    "diagnosis":      14,
    "ask":            120,
    "feature_design": 8,
    # P2.2 — CUMULATIVE planning-round budget per todo across ALL attempts
    # (NOT a per-call cap; that stays "planning": 14). Bounds the re-plan tail
    # measured at up to ~181 rounds across _plan_milestone re-fires. Default
    # 400 = a behavioural no-op on current traffic (max observed 181); tuned
    # DOWN live under completion monitoring. Read via planning_budget.py.
    "planning_total_budget": 400,
}

# stage → the legacy env var that historically set its cap. When NO ops
# flag is set, this env value (if present) is the default — so a prod EB
# env that already tunes e.g. SQ_PLANNER_MAX_ROUNDS keeps working, and the
# flag store simply takes precedence over it. Preserves both knobs.
LEGACY_ENV: dict[str, str] = {
    "planning":       "SQ_PLANNER_MAX_ROUNDS",
    "execution":      "",  # MAX_TOOL_ROUNDS was a hard constant, no env
    "discovery":      "SQ_DISCOVERY_MAX_ROUNDS",
    "deep_analysis":  "SQ_DEEP_ANALYSIS_MAX_ROUNDS",
    "diagnosis":      "SQ_DIAGNOSIS_MAX_ROUNDS",
    "ask":            "SQ_ASK_MAX_ROUNDS",
    "feature_design": "SQ_FEATURE_MAX_ROUNDS",
}


def _default_for(stage: str) -> Optional[int]:
    """Historical default: the legacy env var if set & numeric, else the
    hard-coded DEFAULTS value. This is what applies when no ops flag is set."""
    base = DEFAULTS.get(stage)
    if base is None:
        return None
    env_name = LEGACY_ENV.get(stage) or ""
    if env_name:
        raw = (os.getenv(env_name) or "").strip()
        if raw.isdigit():
            return int(raw)
    return base

# stage → (min, max) clamp. Floors keep a stage from being disabled to 0;
# ceilings stop a runaway that would burn the token budget.
BOUNDS: dict[str, tuple[int, int]] = {
    "planning":       (2, 60),
    "analysis":       (2, 80),
    "execution":      (4, 120),
    "discovery":      (4, 200),
    "deep_analysis":  (4, 300),
    "diagnosis":      (2, 60),
    "ask":            (4, 200),
    "feature_design": (1, 30),
    "planning_total_budget": (40, 800),
}

# The clarification cap lives in the existing flag `clarification_max_rounds`
# (default 3, read in clarification/gate.py). We surface it in the ops
# listing but do NOT own its wiring — kept here so ops sees one full table.
CLARIFICATION_FLAG = "clarification_max_rounds"
CLARIFICATION_DEFAULT = 3


def flag_key(stage: str) -> str:
    return f"max_rounds:{stage}"


def get(stage: str, tenant_id: Optional[str] = None) -> Optional[int]:
    """Effective cap for ``stage`` — the ops override if set, else the
    historical default. Returns ``None`` for a stage with no registered
    default (caller then keeps its own constant). Never raises.
    """
    default = _default_for(stage)
    if default is None:
        return None
    try:
        from flags import get as _flag_get
        raw = _flag_get(flag_key(stage), tenant_id=tenant_id, default=str(default))
        val = int(str(raw).strip())
    except Exception:
        return default
    lo, hi = BOUNDS.get(stage, (1, 400))
    return max(lo, min(hi, val))


def override(stage: str, tenant_id: Optional[str] = None) -> Optional[int]:
    """The ops-set cap for ``stage``, or ``None`` when no flag is set.
    Use when a call site wants to preserve bespoke default logic and only
    honour an EXPLICIT operator override (never raises)."""
    try:
        from flags import get as _flag_get
        raw = _flag_get(flag_key(stage), tenant_id=tenant_id, default=None)
    except Exception:
        return None
    if raw is None:
        return None
    try:
        val = int(str(raw).strip())
    except Exception:
        return None
    lo, hi = BOUNDS.get(stage, (1, 400))
    return max(lo, min(hi, val))


def describe(tenant_id: Optional[str] = None) -> list[dict]:
    """Ops listing: every stage with its default, current effective cap,
    the flag key to change it, and whether an override is active."""
    rows: list[dict] = []
    for stage in DEFAULTS:
        ov = override(stage, tenant_id=tenant_id)
        lo, hi = BOUNDS.get(stage, (1, 400))
        rows.append({
            "stage": stage,
            "default": _default_for(stage),
            "effective": get(stage, tenant_id=tenant_id),
            "overridden": ov is not None,
            "flag_key": flag_key(stage),
            "min": lo,
            "max": hi,
        })
    # clarification — read-only surfacing of the pre-existing flag
    try:
        from flags import get as _flag_get
        _c = _flag_get(CLARIFICATION_FLAG, tenant_id=tenant_id, default=str(CLARIFICATION_DEFAULT))
        _cv = max(1, min(5, int(str(_c).strip())))
    except Exception:
        _cv = CLARIFICATION_DEFAULT
    rows.append({
        "stage": "clarification",
        "default": CLARIFICATION_DEFAULT,
        "effective": _cv,
        "overridden": _cv != CLARIFICATION_DEFAULT,
        "flag_key": CLARIFICATION_FLAG,
        "min": 1, "max": 5,
        "note": "owned by clarification/gate.py; edit via this flag key",
    })
    return rows
