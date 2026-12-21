"""P4: no-progress early-stop — kill the 39-40 round thrash (explore, never write)
and identical-call loops the nudge-only stuck detector misses."""
from __future__ import annotations

from claude_runner import (
    _NO_PROGRESS_MAX_IDLE,
    _NO_PROGRESS_MAX_REPEAT,
    _new_stuck_context,
    _no_progress_reason,
)


def test_fresh_context_is_not_flagged():
    assert _no_progress_reason(_new_stuck_context()) is None


def test_repeated_identical_call_is_flagged():
    s = _new_stuck_context()
    sig = ("read_file", '{"path": "a/b.cs"}')
    s["np_calls"] = [sig] * _NO_PROGRESS_MAX_REPEAT
    r = _no_progress_reason(s)
    assert r and "repeated" in r.lower() and "read_file" in r


def test_varied_calls_below_threshold_ok():
    s = _new_stuck_context()
    s["np_calls"] = [("read_file", str(i)) for i in range(10)]  # all distinct
    s["np_idle"] = 5
    assert _no_progress_reason(s) is None


def test_idle_without_writing_is_flagged():
    s = _new_stuck_context()
    s["np_calls"] = [("bash", str(i)) for i in range(_NO_PROGRESS_MAX_IDLE)]
    s["np_idle"] = _NO_PROGRESS_MAX_IDLE
    r = _no_progress_reason(s)
    assert r and "without writing" in r.lower()


def test_writing_resets_idle_so_healthy_run_passes():
    s = _new_stuck_context()
    # simulate: lots of calls but a write happened recently → idle small
    s["np_calls"] = [("write_file", "x"), ("read_file", "y"), ("bash", "z")]
    s["np_idle"] = 2
    assert _no_progress_reason(s) is None
