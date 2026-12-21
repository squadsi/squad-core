"""R1 "todo depends on another todo -> plan with Sonnet directly" (haikutier
2026-11-07 analysis; Alex approved SHADOW + risk fix 2026-11-08 06:21 «option A +
risk fix»).

Signal (the same one the offline analysis used): ``todo.data.depends_on_todos``
is a non-empty list (titles of prior todos in the same spec, Phase 3 of
spec_generator). In the analysis 10/13 Haiku todos with deps escalated vs 19/46
without (p=.03, held on a time split + leave-one-project-out).

Flag `plan-haiku-deps-direct` = off | shadow | on (default **shadow**):
  * shadow -> ONE structured ``planner_tier_r1_shadow`` log line per planning run
    saying whether R1 WOULD reroute this todo. ZERO routing change.
  * on     -> (NOT enabled) a first-pass todo with deps that would otherwise try
    Haiku goes Sonnet-direct (direct_reason ``has_deps``) for a stable
    ``SQ_PLAN_HAIKU_DEPS_DIRECT_PCT`` (default 50) share of todo ids; the other
    half stays a randomized control. The bucket is the same sha1 ``_bucket`` as
    widen / rollout, SALTED with ``r1:`` so the R1 split is independent of the
    widen split (unsalted, every widened todo that tries Haiku would sit in the
    R1 half too). The shadow line still logs (mode=on) so the KPI keeps working.
  * off    -> nothing (no log line, no routing change).

Everything here is best-effort: it never raises into the planner.
"""
from __future__ import annotations

from typing import Any, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.planner_tier")

PCT_FLAG = "SQ_PLAN_HAIKU_DEPS_DIRECT_PCT"
MODES = ("off", "shadow", "on")
DEFAULT_MODE = "shadow"
DEFAULT_PCT = 50
REASON = "has_deps"
_SALT = "r1:"
_RETRY_REASONS = frozenset({"retry", "sticky_escalated"})


def _pt():
    from v2.agents.planning import planner_tier as pt  # noqa: PLC0415 — planner_tier imports this module
    return pt


def pct(tenant_id: str = "") -> int:
    try:
        return max(0, min(100, int(float(_pt()._flag(PCT_FLAG, str(DEFAULT_PCT), tenant_id)))))
    except Exception as e:  # noqa: BLE001
        _log.warning("planner_tier_r1_bad_pct", error=str(e)[:80])
        return 0


def dep_count(todo: Any) -> int:
    """PURE. len(todo.data.depends_on_todos) (0 for anything malformed)."""
    if not isinstance(todo, dict):
        return 0
    td = todo.get("data") if isinstance(todo.get("data"), dict) else {}
    v = td.get("depends_on_todos")
    return len(v) if isinstance(v, (list, tuple, set)) else 0


def bucket(todo_id: str) -> int:
    return _pt()._bucket(_SALT + str(todo_id or ""))


def decide(*, todo: Any, tier: Optional[dict], reason: str) -> dict:
    """PURE. What R1 (the full rule, 100%) would do with this todo given the tier
    actually chosen. Only a todo that actually got the Haiku tier can be
    rerouted; every other tier is already non-Haiku -> unchanged."""
    pt = _pt()
    tier = tier if isinstance(tier, dict) else {}
    n = dep_count(todo)
    actual = str(tier.get("tier") or "")
    would_reroute = n > 0 and actual == pt.TIER_HAIKU
    return {
        "has_deps": n > 0,
        "dep_count": n,
        "actual_tier": actual,
        "actual_reason": str(reason or "")[:60],
        "would_tier": pt.TIER_SONNET_DIRECT if would_reroute else actual,
        "would_reroute": would_reroute,
        "enforced": str(reason or "") == REASON,
        "widened_class": str(tier.get("widened") or ""),
        "prior_fail": str(reason or "") in _RETRY_REASONS,
    }


def shadow(*, todo: Any, milestone: Any, tenant_id: str, tier: Optional[dict], reason: str) -> None:
    """ONE ``planner_tier_r1_shadow`` line per planning run (flag != off).
    Reads only; never mutates ``tier`` / ``todo``; never raises."""
    try:
        d = decide(todo=todo, tier=tier, reason=reason)
        td = todo if isinstance(todo, dict) else {}
        ms = milestone if isinstance(milestone, dict) else {}
        tid = str(td.get("id") or ms.get("todo_id") or "")
        mid = str(ms.get("id") or "")
        _log.info("planner_tier_r1_shadow", mode="shadow", todo_id=tid[:40], milestone_id=mid[:40],
                  tenant_id=str(tenant_id or "")[:40], r1_split_in=bucket(tid or mid) < pct(tenant_id), **d)
    except Exception as e:  # noqa: BLE001 — telemetry must never break planning
        _log.debug("planner_tier_r1_shadow_failed", error=str(e)[:120])


__all__ = ["MODES", "PCT_FLAG", "REASON", "bucket", "decide", "dep_count",
           "pct", "shadow"]
