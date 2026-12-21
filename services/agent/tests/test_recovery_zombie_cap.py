"""Regression for 2026-05-24 zombie incident.

90 specs + 213 milestones swept manually after sitting in non-terminal
state for 9-26 DAYS. Recovery had been silently re-firing the same
broken pipeline forever — no attempt counter survived restarts, no
sweep retired the orphans, no cap converted "I've tried 3 times and
nothing changed" into a clean `failed` status.

This module pins four guarantees:

1. MAX_RECOVERY_RETRIES is set to 3 (founder rule 2026-05-24).
2. auto-kill-enabled defaults to ON (was OFF, which made the
   retry counter reset to 0 instead of failing the session).
3. v2/recovery_agent has a `sweep_zombies_once` async function that
   marks non-terminal specs/milestones idle >24h as failed.
4. job_queue/worker.py registers `zombie_sweep` as an hourly cron.
"""
from __future__ import annotations


def test_max_recovery_retries_is_3():
    """Founder rule (2026-05-24): cap at 3 retries, then mark failed
    cleanly. Earlier value was 2 with auto-kill disabled, which made
    the cap meaningless."""
    from v2.recovery_agent import MAX_RECOVERY_RETRIES
    assert MAX_RECOVERY_RETRIES == 3, (
        f"MAX_RECOVERY_RETRIES should be 3 (founder rule 2026-05-24); "
        f"got {MAX_RECOVERY_RETRIES}"
    )


def test_sweep_zombies_once_exists_and_is_async():
    """The zombie sweep must exist and be async (cron jobs are
    awaited)."""
    import inspect

    from v2.recovery_agent import sweep_zombies_once
    assert inspect.iscoroutinefunction(sweep_zombies_once), (
        "sweep_zombies_once must be `async def` so the worker can "
        "await it from the hourly cron"
    )


def test_sweep_zombies_once_kills_non_terminal_aged_rows(monkeypatch):
    """The sweep must execute UPDATE statements targeting EVERY entity
    type with lifecycle state that can accumulate zombies.

    2026-05-24 incident drove this list. The exhaustive audit found
    1356 zombies across 8 tables. The sweep now covers all of them.

    Per feedback_no_zombies_rule (HARD RULE): adding a new state
    column requires adding a sweep rule. This test fails loudly if
    any of the covered tables is dropped."""
    import inspect

    from v2.recovery_agent import sweep_zombies_once
    src = inspect.getsource(sweep_zombies_once)
    for required in (
        "UPDATE specs",
        "UPDATE milestones",
        "UPDATE todos",
        "UPDATE preview_deployments",
        "UPDATE repo_status",
        "UPDATE user_stories",
        "UPDATE features",
        "UPDATE v2_sprints",
    ):
        assert required in src, (
            f"REGRESSION: sweep must include `{required}` per "
            f"feedback_no_zombies_rule. Removing it lets that table's "
            f"non-terminal rows accumulate as zombies."
        )
    assert "INTERVAL '24 hours'" in src
    # State-fragment orphan clearance — per feedback_no_zombies_rule §3
    # "Every claim/lock fragment ... needs orphan-detection + cleanup".
    # Three fragments leak independently of row-level zombies:
    #   - kickoff_lock with stale kickoff_locked_at
    #   - data.finalize_in_progress with stale finalize_started_at
    #   - claim_fingerprint on terminal milestones
    assert "kickoff_lock = NULL" in src and "kickoff_locked_at IS NOT NULL" in src, (
        "Sweep must clear orphan v2_sessions.kickoff_lock when "
        "kickoff_locked_at hasn't been bumped past the safety window"
    )
    assert "INTERVAL '2 hours'" in src, (
        "Orphan kickoff_lock threshold must be 2h (4× KICKOFF_STALE_AFTER_S)"
    )
    assert "finalize_in_progress" in src and "finalize_started_at" in src, (
        "Sweep must clear orphan v2_sessions.data.finalize_in_progress"
    )
    assert "INTERVAL '6 hours'" in src, (
        "Orphan finalize lock threshold must be 6h (3× the 2h finalize TTL)"
    )
    assert "claim_fingerprint = NULL" in src, (
        "Sweep must NULL claim_fingerprint on terminal milestones"
    )
    # Per-table terminal sets — must be enumerated explicitly so a
    # new state added later (intended terminal) gets reviewed before
    # the sweep would falsely kill it.
    norm = src.replace(" ", "")
    # specs repaint: the 2026-08-11 audit replaced the hardcoded 4-state list
    # (which repainted honest terminals no_changes_needed/partial_success/…
    # as `failed` 24h later) with the canonical 8-state SPEC_TERMINAL. Verify it
    # references the shared constant AND that constant covers every terminal.
    assert "NOTIN{_SPEC_TERMINAL_IN}" in norm
    from v2.recovery_agent import _SPEC_TERMINAL_IN
    for _st in ("completed", "failed", "rejected", "cancelled", "expired",
                "partial_success", "generation_failed", "no_changes_needed"):
        assert f"'{_st}'" in _SPEC_TERMINAL_IN
    assert "complete','failed','cancelled','skipped" in norm
    assert "completed','failed','cancelled','skipped','rejected" in norm  # todos
    assert "sprint_completed','sprint_failed','sprint_cancelled" in norm
    assert "failed','cancelled','succeeded','terminated','completed" in norm  # previews
    assert "indexed','error','failed','completed','ready" in norm  # repo_status


def test_worker_registers_zombie_sweep_cron():
    """job_queue/worker.py must register `zombie_sweep` as a function
    AND wire it into cron_jobs. Source-level read (avoids the arq
    dependency in local dev)."""
    from pathlib import Path

    worker_src = (Path(__file__).parent.parent / "job_queue" / "worker.py").read_text()

    # Function exists
    assert "async def zombie_sweep(ctx)" in worker_src, (
        "worker.py must define `async def zombie_sweep(ctx)`"
    )
    # Registered in WorkerSettings.functions list AND cron_jobs list.
    # Count occurrences: definition (1) + functions list (1) + cron
    # entry (1) = at least 3. Less than 3 means the cron wiring is
    # missing.
    assert worker_src.count("zombie_sweep") >= 3, (
        f"zombie_sweep must appear in: function definition + "
        f"WorkerSettings.functions list + cron_jobs list. Found "
        f"{worker_src.count('zombie_sweep')} occurrences"
    )


def test_per_milestone_retry_cap_in_stranded_scan():
    """The per-milestone cap MUST be implemented inside
    `_recover_stranded_milestones`. Source-level check: the function
    must read `data->>'recovery_attempts'`, bump it, and mark exhausted
    milestones failed before re-firing the kickoff."""
    import inspect

    from v2.recovery_agent import _recover_stranded_milestones
    src = inspect.getsource(_recover_stranded_milestones)
    assert "recovery_attempts" in src, (
        "_recover_stranded_milestones must read & bump "
        "data->>'recovery_attempts' so the cap survives restarts"
    )
    assert "MAX_RECOVERY_RETRIES" in src, (
        "_recover_stranded_milestones must compare attempts against "
        "MAX_RECOVERY_RETRIES"
    )
    assert "exhausted" in src.lower(), (
        "_recover_stranded_milestones must log/mark exhausted "
        "milestones explicitly so ops can see the cap firing"
    )


def test_reconcile_partial_success_specs_exists_and_async():
    """Reconciler for `partial_success` aged >2h MUST exist + be async
    (called from the recovery monitor loop, which awaits it).

    Per project_reconciler_guarantee — every spec must reach a
    terminal state. `partial_success` is non-terminal; the 24h zombie
    sweep was too slow. Live incident 2026-05-24: spec sat 5h until
    a human caught it."""
    import inspect

    from v2.recovery_agent import _reconcile_partial_success_specs
    assert inspect.iscoroutinefunction(_reconcile_partial_success_specs), (
        "_reconcile_partial_success_specs must be `async def` so the "
        "recovery monitor loop can await it"
    )


def test_reconcile_partial_success_targets_correct_state_and_threshold():
    """Source-level check: must filter on state='partial_success' AND
    apply a configurable grace period (default 7200s = 2h) BEFORE
    marking failed. Catches anyone who tightens the grace too low
    (would kill in-flight chain-walk recoveries) or removes the
    state filter (would touch every spec)."""
    import inspect

    from v2.recovery_agent import _reconcile_partial_success_specs
    src = inspect.getsource(_reconcile_partial_success_specs)
    assert "partial_success" in src
    assert "SQ_PARTIAL_SUCCESS_GRACE_S" in src, (
        "grace period must be env-configurable for ops"
    )
    assert "7200" in src, "default grace must be 2h (7200s)"
    # The reconciler must aggregate per-milestone errors into the
    # final reason so admin/customer surfaces show WHY it failed.
    assert "last_error" in src
    # And it must mark spec terminal (state='failed').
    assert "state = 'failed'" in src


def test_recovery_monitor_loop_invokes_partial_success_reconciler():
    """`run_recovery_agent`'s monitor loop must invoke
    `_reconcile_partial_success_specs`. Source-level guard against
    accidental removal — without it `partial_success` specs sit
    untouched for 24h until zombie_sweep retires them."""
    import inspect

    from v2.recovery_agent import run_recovery_agent
    src = inspect.getsource(run_recovery_agent)
    assert "_reconcile_partial_success_specs" in src, (
        "monitor loop must await _reconcile_partial_success_specs each tick"
    )
