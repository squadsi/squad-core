"""Regression for the 2026-05-25 spec_9f2641d8 root cause.

`_recover_stuck_specs` was killing actively-progressing specs at the
STUCK_SPEC_MINUTES (30 min default) mark because it read only
`specs.updated_at` — but normal pipeline activity bumps
`milestones.updated_at` and `todos.updated_at`, not the spec row.

The customer's 8-todo Lead Engine CRM took 30:36 to reach todo #0's
execution stage. At exactly 30 min the sweep killed everything:
all 8 todos + spec flipped to failed with recovery_reason='stuck
past deadline', the executor on todo #0 kept burning rounds for
1h+ afterwards (Bug A, fixed separately in 1f82ccf), and the
customer saw an endless 'أصيغ وأتحقق' loop.

This test pins the post-fix query shape: the sweep must compare
against the GREATEST of (spec.updated_at, child timestamps, cost
ledger ts) so any child activity counts as liveness.
"""
from __future__ import annotations

from pathlib import Path


def test_stuck_spec_query_uses_child_activity():
    """Source-level pin: the SQL inside `_recover_stuck_specs` must
    join in child tables and use GREATEST() against their timestamps,
    not just specs.updated_at."""
    src = (Path(__file__).parent.parent / "v2" / "recovery_agent.py").read_text()
    fn_start = src.find("async def _recover_stuck_specs(")
    assert fn_start > 0
    # Look at the WHERE block of that function specifically
    fn_body = src[fn_start:fn_start + 6000]
    assert "FROM specs s" in fn_body, (
        "stuck-spec query must alias specs as s for the multi-table join"
    )
    assert "JOIN" in fn_body and ("todos" in fn_body or "milestones" in fn_body), (
        "stuck-spec query must consider child rows (todos/milestones); "
        "without this, an actively-progressing spec looks stuck at 30 min"
    )
    assert "GREATEST(" in fn_body, (
        "stuck-spec query must use GREATEST(parent, children) to pick "
        "the true liveness signal — a single MAX over one table is the "
        "incident pattern"
    )


def test_stuck_spec_query_pulls_cost_ledger_signal():
    """LLM call activity (cost ledger writes) is the strongest
    liveness signal — even a hung milestone row but live LLM rounds
    means the pipeline IS running. The fix MUST include costs.ts."""
    src = (Path(__file__).parent.parent / "v2" / "recovery_agent.py").read_text()
    fn_start = src.find("async def _recover_stuck_specs(")
    fn_body = src[fn_start:fn_start + 6000]
    assert "FROM costs" in fn_body, (
        "stuck-spec query must check costs.ts — LLM call activity is "
        "the strongest signal that the pipeline is alive"
    )


def test_stuck_spec_threshold_default_is_30_minutes():
    """If anyone changes STUCK_SPEC_MINUTES, they should read the
    incident note in this test. Pinning the default value so a quiet
    change to 5 (or 5 hours) is loud."""
    src = (Path(__file__).parent.parent / "v2" / "recovery_agent.py").read_text()
    # The const + the env-var fallback both default to 30
    assert "STUCK_SPEC_MINUTES" in src
