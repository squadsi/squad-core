"""Regression for 2026-05-25 incident (spec_9f2641d8c14a4bb7).

Failure mode reconstructed from prod DB:

  - Spec was marked `state='failed'` (sibling-cascade)
  - Parent session stayed in `state='spec_executing_parallel'`
  - Executor on todo #0 kept burning rounds for 1h+ because its
    cancel poll only read session.state
  - Customer saw 40+ progress messages over 9 min

Two fixes pinned here:

1. `v2.cancellation.get_spec_state(spec_id)` reads `specs.state`
   with the same retry + TTL cache contract as `get_session_state`.

2. `claude_runner.run_claude_code` now polls BOTH session.state AND
   spec.state at the top of every executor round. Halts the loop
   when EITHER is terminal — closes the window where a cascade
   diverges the two state machines.

Plus a source-level pin that `recovery_agent._sweep_failed_spec_orphan_claims`
exists + is wired into the periodic monitor loop (Bug B).
"""
from __future__ import annotations

import inspect

# ── Bug A — cancellation helper ────────────────────────────────────────

def test_get_spec_state_exported():
    """The helper is the seam executors use. Pin its signature."""
    from v2.cancellation import get_spec_state
    sig = inspect.signature(get_spec_state)
    assert "spec_id" in sig.parameters
    # force_refresh is an opt-in to bypass the cache — must stay kwarg-only
    # (kwargs after a *) so positional callers can't accidentally trip the
    # cache lookup.
    assert sig.parameters["force_refresh"].kind == inspect.Parameter.KEYWORD_ONLY


def test_get_spec_state_returns_empty_on_blank_id():
    """No DB call when spec_id is empty — defensive contract."""
    from v2.cancellation import get_spec_state
    assert get_spec_state("") == ""


def test_get_spec_state_uses_specs_table(monkeypatch):
    """Source-level: must SELECT FROM specs (not v2_sessions). A
    refactor that points the query at sessions would silently
    re-introduce the bug — both helpers would return identical
    values and the executor's spec-state check would be a no-op."""
    from pathlib import Path
    src = (Path(__file__).parent.parent / "v2" / "cancellation.py").read_text()
    assert "def get_spec_state" in src
    # The query in get_spec_state's body MUST hit `specs` not `v2_sessions`.
    body_start = src.find("def get_spec_state")
    body_end = src.find("\n\ndef ", body_start)
    body = src[body_start:body_end] if body_end > 0 else src[body_start:]
    assert "FROM specs WHERE id" in body, (
        "get_spec_state must query the specs table, not v2_sessions"
    )


# ── Bug A — executor wiring ────────────────────────────────────────────

def test_executor_cancel_check_polls_both_session_and_spec():
    """Source-level pin: claude_runner.run_claude_code imports
    get_spec_state AND uses it inside the cancel-check block."""
    from pathlib import Path
    src = (Path(__file__).parent.parent / "claude_runner.py").read_text()
    assert "get_spec_state" in src, (
        "claude_runner must import get_spec_state for the spec-state check"
    )
    # Specifically inside run_claude_code's loop, both states are read
    # and the loop halts when EITHER hits a terminal value.
    rcc_start = src.find("async def run_claude_code")
    assert rcc_start > 0
    rcc_body = src[rcc_start:rcc_start + 200000]
    # Both lookups present
    assert "_gss_cr(_cancel_sid)" in rcc_body
    assert "_gsp_cr(" in rcc_body
    # OR-condition on terminal states (not a sequential pair of ifs).
    assert "_sess_st in _terminal or _spec_st in _terminal" in rcc_body, (
        "the cancel check must halt when EITHER session OR spec is "
        "terminal — separate sequential checks miss the cascade window"
    )


# ── Bug B — recovery sweep ─────────────────────────────────────────────

def test_failed_spec_orphan_claim_sweep_exists():
    """The sweep that closes the spec_9f2641d8 incident pattern.
    Pin its existence + the SQL conditions that distinguish it from
    `_recover_stranded_milestones`."""
    from pathlib import Path
    src = (Path(__file__).parent.parent / "v2" / "recovery_agent.py").read_text()
    assert "async def _sweep_failed_spec_orphan_claims" in src, (
        "the failed-spec orphan-claim sweep is missing — spec_9f2641d8 "
        "incident pattern will recur"
    )
    # SQL signature — must restrict to specs in a TERMINAL state and
    # milestones in a NON-terminal status, behind a staleness guard.
    # 2026-06-27 (c4c7ff6): the claim requirement was DELIBERATELY dropped
    # — the dominant 24h zombie was claim-LESS non-terminal milestones on a
    # terminal spec, which the old `claim_fingerprint IS NOT NULL` filter
    # let escape. The staleness guard (not a claim) now prevents racing a
    # spec mid-finalization. Do NOT re-add a claim filter here.
    block_start = src.find("async def _sweep_failed_spec_orphan_claims")
    # Window widened 4000 -> 6000 (2026-08-16): the added docstring + coverage
    # comment pushed the SQL conditions past the old window.
    block = src[block_start:block_start + 6000]
    # 2026-08-16: the sweep now targets ANY terminal spec — widened to include
    # the SUCCESSFUL terminals (completed / completed_unverified), because a
    # milestone stuck `executing` under a successfully-finalized spec (a sibling
    # terminalized it while this one was mid-flight — spec_7bea372df8) was reaped
    # by nothing. Pin that the successful terminals are covered.
    assert "'completed'" in block and "'completed_unverified'" in block, (
        "sweep must also reap orphan milestones under successfully-finalized "
        "specs, not only failed/cancelled/expired/partial_success"
    )
    assert "'partial_success'" in block, (
        "sweep must still cover the failed/partial terminals (2026-06-27)"
    )
    assert "m.status IN ('planning', 'executing')" in block, (
        "sweep must release claims on non-terminal milestones only"
    )
    assert "m.updated_at < NOW() - INTERVAL" in block, (
        "sweep must keep a staleness guard — it replaced the claim filter "
        "to avoid racing a spec mid-finalization (c4c7ff6)"
    )
    # 2026-08-16: a milestone that already opened a PR is terminalized as
    # `complete` (it SHIPPED), never `failed`; a PR-less orphan is `failed`.
    assert ("stranded_shipped_reaped" in block
            and "orphan_on_terminal_spec" in block), (
        "recovery_reason markers are the audit trail — shipped→complete vs "
        "orphan→failed; don't remove them"
    )


def test_failed_spec_orphan_claim_sweep_wired_into_monitor_loop():
    """The sweep must run in the periodic monitor loop, not only on
    boot — a healthy fleet without restarts won't catch the pattern
    otherwise."""
    from pathlib import Path
    src = (Path(__file__).parent.parent / "v2" / "recovery_agent.py").read_text()
    # The monitor `while True:` body must call the sweep
    loop_start = src.find("while True:")
    assert loop_start > 0
    # Window widened 4000 -> 8000 (2026-07-10): the leader re-election
    # logic (acquire/demote/leaderless-alert) now sits at the top of the
    # monitor loop, pushing the sweep calls further down the same body.
    loop_body = src[loop_start:loop_start + 8000]
    assert "_sweep_failed_spec_orphan_claims" in loop_body, (
        "sweep is defined but never invoked from the monitor loop"
    )


# ── Cross-fix interaction ──────────────────────────────────────────────

def test_executor_pulls_spec_id_from_pr_meta():
    """The spec_id used for the cancel check comes from pr_meta — pin
    the field name so a refactor of pr_meta keys doesn't silently
    break the cross-state check."""
    from pathlib import Path
    src = (Path(__file__).parent.parent / "claude_runner.py").read_text()
    rcc_start = src.find("async def run_claude_code")
    rcc_body = src[rcc_start:rcc_start + 200000]
    assert "_cancel_spec_id = (pr_meta or {}).get(\"spec_id\")" in rcc_body, (
        "_cancel_spec_id must be derived from pr_meta['spec_id'] — "
        "any other source breaks the cross-state check"
    )
