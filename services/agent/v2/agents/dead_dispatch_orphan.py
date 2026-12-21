"""Detect a DEAD DISPATCH-ORPHAN spec — one stranded in `executing`/`generating`
that never produced any work, so a restart killed its worker before the DAG was
even built.

Why a separate, narrow net: the general stuck-spec sweep (`RECOVER_STUCK_SPECS_
ENABLED`) is DISABLED by founder rule since 2026-04-27 — it over-killed
legitimately-long executing specs (spec_9f2641d8, killed at 30 min while the
executor was actively firing LLM calls). That fear is real for a spec that HAS
work in flight. But a spec sitting in `executing`/`generating` with ZERO todos and
ZERO milestones has, by definition, produced NOTHING — a live spec materialises
todos within seconds. So "no work at all + idle past a short threshold" is an
unambiguous dispatch-orphan (its worker died at/ before DAG build — e.g. a deploy
restart, live: spec_83e393ce after the 2026-09-17 deploy), NOT a slow build. That
narrow slice is safe to reap fast without touching the class the founder protected.

Pure + defensive: any bad input → False (never reaps on uncertainty).
"""
from __future__ import annotations

# Only these non-terminal states are dispatch/execution stages a worker owns.
_ORPHANABLE_STATES = frozenset({"executing", "generating"})

# A live spec builds todos within seconds; give generous slack so a genuinely
# just-dispatched spec mid-DAG-build is never touched. Env-overridable.
DEFAULT_ORPHAN_IDLE_SECONDS = 1200  # 20 minutes


def is_dead_dispatch_orphan(
    *,
    state: str,
    todo_count: int,
    milestone_count: int,
    idle_seconds: float,
    threshold_seconds: float = DEFAULT_ORPHAN_IDLE_SECONDS,
) -> bool:
    """True when a spec is a dead dispatch-orphan: in a worker-owned dispatch state
    (`executing`/`generating`), with ZERO todos AND ZERO milestones (never built
    any work), idle past ``threshold_seconds``. Such a spec cannot self-progress —
    reap it (fail + notify) instead of leaving it stranded forever. A spec with ANY
    todo/milestone is EXCLUDED (that is the slow-but-alive class the general sweep
    is deliberately disabled for). Pure; ``False`` on any malformed input."""
    if str(state or "").strip().lower() not in _ORPHANABLE_STATES:
        return False
    # numeric-only, no exception swallow: any non-number → not reaped (uncertain)
    if not (isinstance(todo_count, int) and isinstance(milestone_count, int)):
        return False
    if todo_count != 0 or milestone_count != 0:
        return False
    if not isinstance(idle_seconds, (int, float)) or not isinstance(
        threshold_seconds, (int, float)
    ):
        return False
    return float(idle_seconds) >= float(threshold_seconds)
