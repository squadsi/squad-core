"""dead_dispatch_orphan — reap a spec stranded in executing/generating that never
built any work (a restart killed its worker at dispatch). Narrow + safe: NEVER
touches a spec that has any todo/milestone (the slow-but-alive class the general
sweep is disabled for). Live: spec_83e393ce, orphaned by the 2026-09-17 deploy.
"""
from v2.agents.dead_dispatch_orphan import DEFAULT_ORPHAN_IDLE_SECONDS, is_dead_dispatch_orphan


def _orphan(**kw):
    base = dict(state="executing", todo_count=0, milestone_count=0,
                idle_seconds=DEFAULT_ORPHAN_IDLE_SECONDS + 1)
    base.update(kw)
    return is_dead_dispatch_orphan(**base)


def test_zero_work_idle_orphan_is_reaped():
    assert _orphan() is True
    assert _orphan(state="generating") is True


def test_any_work_is_never_reaped():
    # the slow-but-alive class the founder protected — MUST be excluded
    assert _orphan(todo_count=1) is False
    assert _orphan(milestone_count=1) is False
    assert _orphan(todo_count=3, milestone_count=2) is False


def test_not_idle_long_enough_is_not_reaped():
    assert _orphan(idle_seconds=DEFAULT_ORPHAN_IDLE_SECONDS - 60) is False
    assert _orphan(idle_seconds=5) is False  # just dispatched, mid-DAG-build


def test_only_dispatch_states():
    for st in ("completed", "planning", "analyzing", "awaiting_input", "failed", ""):
        assert is_dead_dispatch_orphan(
            state=st, todo_count=0, milestone_count=0,
            idle_seconds=99999) is False, st


def test_threshold_boundary_and_custom():
    assert _orphan(idle_seconds=DEFAULT_ORPHAN_IDLE_SECONDS) is True  # >= boundary
    assert is_dead_dispatch_orphan(
        state="executing", todo_count=0, milestone_count=0,
        idle_seconds=300, threshold_seconds=120) is True


def test_defensive_on_bad_shapes():
    assert is_dead_dispatch_orphan(
        state="executing", todo_count="x", milestone_count=0, idle_seconds=99999) is False
    assert is_dead_dispatch_orphan(
        state=None, todo_count=0, milestone_count=0, idle_seconds=99999) is False
    assert is_dead_dispatch_orphan(
        state="executing", todo_count=0, milestone_count=0, idle_seconds="nope") is False
