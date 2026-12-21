"""partial_success reconciler must not erase honest terminal verdicts.

Incident 2026-07-19 (spec_9d7ece67): finalize closed a spec as
partial_success — 2 milestones DELIVERED PRs, 1 honestly failed. Two
hours later the reconciler (written 2026-05-24 for the limbo case, when
nothing ever settled partial_success) repainted the spec 'failed'; the
customer panel showed every task red over delivered work.

Pins by source inspection (the sweep needs a live DB):
  1. skip-terminal guard: delivered>0 + terminal session → SKIP, never
     rewritten to failed.
  2. self-repair sweep: previously mis-failed specs (our signature +
     delivered work + terminal session) are restored to partial_success.
"""
import inspect

from v2 import recovery_agent as ra


def _src():
    return inspect.getsource(ra)


def test_skip_terminal_guard_wired():
    src = _src()
    assert "reconciler.partial.skip_terminal" in src
    assert "skipped_terminal" in src
    # The guard keys on delivered work + a terminal session, then skips.
    assert '_delivered > 0 and _sess_state in ("completed", "closed", "failed")' in src


def test_restore_sweep_wired():
    src = _src()
    assert "reconciler.partial.restored_mis_failed" in src
    assert "%partial_success reconciler:%" in src
    # Restore requires delivered work AND a terminal session — never a
    # blind un-fail.
    assert src.index("state = 'partial_success'") > 0
    restore_block = src[src.index("Self-repair (2026-07-19)"):]
    assert "m.status = 'complete'" in restore_block
    assert "COALESCE(m.pr_url, '') <> ''" in restore_block
    assert "s.state IN ('completed', 'closed', 'failed')" in restore_block


def test_restore_sweep_runs_before_early_return():
    """2026-07-19 bug: the sweep sat AFTER `if not stuck: return out`, so it
    never ran when no spec currently sat in partial_success — which is
    precisely the state after a mis-fail. Pin the order."""
    src = _src()
    sweep_at = src.index("Self-repair (2026-07-19)")
    fn_at = src.index("Self-repair (2026-07-19)")  # anchor
    early_return_at = src.index("if not stuck:", fn_at - 4000)
    assert sweep_at < early_return_at
