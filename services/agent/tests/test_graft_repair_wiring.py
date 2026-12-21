"""Executor-discipline graft REPAIR wiring (the 'arm').

Source-inspection tests (no heavy execution): the commit gate's graft signal
propagates out of run_claude_code, and the per-todo repair loop consumes the
directive shadow by default, bounded, never blocks.
"""
from __future__ import annotations

import inspect

import pytest

pytestmark = pytest.mark.unit


def test_claude_runner_propagates_grafts_to_result():
    import claude_runner
    src = inspect.getsource(claude_runner.run_claude_code)
    # Init is unconditional (never NameErrors the success return) + set from the
    # commit-gate result + surfaced on the return dict.
    assert "_graft_records: list = []" in src
    assert 'getattr(_ct_result, "grafts"' in src
    assert '"grafts":' in src and "_graft_records," in src


def test_repair_loop_is_direct_and_bounded():
    from v2.orchestration import spec_pipeline
    # body moved to _inner by terminal-write guard wrapper (2026-07-10)
    src = inspect.getsource(spec_pipeline._run_one_serial_todo_inner)
    # Direct activation (no-shadow-during-core): no graft-repair flag.
    assert 'os.getenv("SQ_" + "GRAFT_REPAIR"' not in src
    assert "_graft_apply" not in src
    # Consumes the directive the commit gate attached, re-runs on any directive.
    assert 'g.get("repair_directive")' in src
    assert "if _gd:" in src
    assert "_current_task = task_text" in src
    # Bounded — reuses the existing repair-iteration cap (a safety BOUND, not a
    # shadow toggle); never an unbounded loop, never blocks.
    assert "_repair_iter < _max_repair_iters" in src
    assert "graft detected" in src


def test_repair_iteration_escalates_the_model():
    # QUALITY v3 escalation ladder: a repair iteration (>1) re-runs on the NEXT
    # model in the stage chain — reuses the existing _retry_priority_var, with a
    # guaranteed reset so it never leaks to later model calls.
    from v2.orchestration import spec_pipeline
    # body moved to _inner by terminal-write guard wrapper (2026-07-10)
    src = inspect.getsource(spec_pipeline._run_one_serial_todo_inner)
    assert "_retry_priority_var as _rpv" in src
    assert "_rpv.set(_repair_iter - 1)" in src      # escalate on repair iters
    assert "if _repair_iter > 1:" in src            # never on the first attempt
    assert "_rpv.reset(_esc_tok)" in src            # guaranteed reset (finally)
