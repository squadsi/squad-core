"""The stall sweep must not KILL a live run whose heartbeat was starved.

2026-09-11 (spec_98b4aee9 / spec_20802c8a): the heartbeat is an async task on the
execution loop; a blocking provider call (kimi-k3) starves it, so heartbeat_at
freezes while the executor keeps billing model calls. The 30-min sweep then
marked those LIVE runs `failed` (spec_20802c8a's executor emitted a call 21 min
AFTER its last heartbeat). The costs table is a liveness signal independent of the
starve-able heartbeat.

Source-level pins (file-read; resumer pulls the heavy pipeline under 3.9).
"""
import os

_AGENT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_RES = os.path.join(_AGENT, "v2", "orchestration", "resumer.py")


def _src():
    with open(_RES, encoding="utf-8") as f:
        return f.read()


def test_liveness_helper_exists_and_is_todo_keyed_time_bounded():
    s = _src()
    assert "def _executor_alive_within(" in s
    # 2026-09-13 (fable): keyed on costs.todo_id — a REAL populated column. The
    # prior `metadata->>'milestone_id'` matched nothing (never written), so this
    # liveness gate was a silent prod no-op. Must NOT regress back to it. Scope
    # the check to THIS function (a separate observability helper legitimately
    # still uses metadata->>'milestone_id' with a project fallback).
    fn = s[s.index("def _executor_alive_within("):]
    fn = fn[:fn.index("\ndef ", 1)]
    assert "WHERE todo_id = %s" in fn
    assert "WHERE metadata->>'milestone_id'" not in fn   # the dead query form
    assert "make_interval(mins => %s)" in fn
    assert "FROM costs" in fn


def test_heartbeat_refresh_helper_exists():
    s = _src()
    assert "def _refresh_heartbeat(" in s
    assert "SET heartbeat_at = NOW()" in s
    assert "status = 'executing'" in s


def test_liveness_gate_runs_before_fail_and_autoresume():
    s = _src()
    # Compare the CALL SITES in the sweep loop (distinctive arg forms), not the
    # helper defs (which live after the loop in file order).
    i_gate_call = s.index("and _executor_alive_within(")
    i_autoresume = s.index('and _auto_resume_stalled(row["milestone_id"], "executing")')
    # the MAIN-path mark-failed (`updated = _mark_failed(...)`) — anchored so the
    # NEW lock-held-zombie branch's own `_mark_failed(...)` (which is itself
    # liveness-gated, see below) doesn't match as the first occurrence.
    i_markfail = s.index('updated = _mark_failed(row["milestone_id"], err)')
    assert i_gate_call < i_autoresume < i_markfail, \
        "liveness gate must precede both auto-resume and mark-failed"


def test_lock_held_zombie_recovery_is_liveness_gated():
    # The lock-held-zombie force-fail (2026-09-13, spec_b2c7cb) must NOT kill a
    # live run: it fires only when _should_break_stale_lock says so, and that
    # decision is fed _executor_alive_within(...) and requires status=='executing'
    # + NOT alive + frozen past the hard ceiling.
    s = _src()
    seg = s[s.index("if _should_break_stale_lock("):s.index("# Transiently-wedged")]
    assert "_executor_alive_within(" in seg          # liveness fed into the decision
    assert "_mark_failed(row[\"milestone_id\"], err)" in seg
    # the decision helper itself bails (returns False) when executor_alive
    assert 'or executor_alive:' in s
    assert '_os.getenv("SQ_RESUMER_LOCK_HELD_CEILING_MIN"' in s


def test_gate_skips_not_kills_when_alive():
    s = _src()
    # the alive branch refreshes heartbeat + continues (does NOT fail/redispatch)
    seg = s[s.index("LIVENESS GATE"):s.index("Transiently-wedged EXECUTING stall")]
    assert "_refresh_heartbeat(" in seg
    assert "continue" in seg
    assert "stall_skipped_executor_alive" in seg


def test_alive_window_default_is_tighter_than_stall_window():
    s = _src()
    assert 'SQ_RESUMER_EXECUTOR_ALIVE_MIN", "10"' in s  # 10 < 30 (_STALL_EXEC_MINUTES)
