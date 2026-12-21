"""test_states_source.py — v2/states.py is the single state truth (P0.2).

Six drifted terminal-state lists existed at audit time; two admin lists
were stale within HOURS of no_changes_needed shipping. These pins keep
every live consumer on the canonical sets.
"""
from __future__ import annotations

import inspect

from v2 import states


def test_canonical_matches_migration_constraint():
    # migration 026 + 067 + 079 CHECK list, verbatim
    assert states.SPEC_STATES == frozenset({
        "generating", "generation_failed", "pending_approval", "approved",
        "revising", "rejected", "executing", "completed", "partial_success",
        "failed", "cancelled", "expired", "no_changes_needed",
        "completed_unverified",
    })
    assert states.SPEC_TERMINAL | states.SPEC_ACTIVE == states.SPEC_STATES
    assert not (states.SPEC_TERMINAL & states.SPEC_ACTIVE)
    # reap semantics preserved exactly (excludes completed + no-work terminals)
    assert states.SPEC_SIBLING_REAP == frozenset({
        "failed", "partial_success", "cancelled", "expired", "rejected"})
    assert "no_changes_needed" in states.SPEC_TERMINAL


def test_live_consumers_import_canonical():
    import commands.bootstrap as bootstrap
    from v2 import spec as vspec
    from v2 import stuck_invariant
    assert vspec._SPEC_STATES is states.SPEC_STATES
    assert vspec._SPEC_TERMINAL_STATES is states.SPEC_SIBLING_REAP
    assert bootstrap._SPEC_TERMINAL is states.SPEC_TERMINAL
    assert stuck_invariant._TERMINAL_STATES is states.SESSION_TERMINAL


def test_recovery_agent_no_longer_hardcodes():
    from v2 import recovery_agent as ra
    assert set(ra.TERMINAL_STATES) == states.SESSION_TERMINAL
    assert ra._MS_TERMINAL_FOR_RECOVERY is states.MILESTONE_TERMINAL


def test_stale_admin_lists_fixed():
    """admin_benchmark + admin_specs_lifecycle were missing
    generation_failed AND no_changes_needed — the drift disease live."""
    import api.admin_benchmark as ab
    import api.admin_specs_lifecycle as al
    assert ab._SPEC_TERMINAL is states.SPEC_TERMINAL
    assert al._SPEC_TERMINAL is states.SPEC_TERMINAL


def test_db_supervision_count_uses_canonical():
    import db
    src = inspect.getsource(db.count_active_assigned_specs)
    assert "_spec_terminal_list()" in src
    assert "'completed','partial_success'" not in src  # literal gone
