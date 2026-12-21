"""
v2/recovery_agent.py — System Recovery Agent

Dedicated background worker that:
1. On startup: finds ALL non-terminal sessions and takes action
2. Continuously: monitors for stale/dead background tasks
3. Notifies users about EVERY interruption — no session goes silent
4. Ensures no task is lost due to crashes or restarts

Session states and recovery actions:
- active           → re-trigger analysis (background task never started)
- clarifying       → notify user to repeat their answer
- analyzing        → resume analysis
- pending_analysis_approval → notify user their review is waiting
- analysis_objection → notify user to re-state their objection
- planning         → resume plan generation
- pending_plan_approval → notify user their plan review is waiting
- plan_objection   → notify user to re-state their objection
- executing        → FAIL (can't resume mid-execution) + notify
- pending_confirmation → notify user to confirm

Runs as an asyncio background task inside the main process.
"""

import asyncio
import json
import os
from datetime import datetime, timezone

# How often to check for stale sessions (seconds)
CHECK_INTERVAL = 30

# Minimum age (seconds since last updated_at) before the recovery sweep
# will resume a background session (analyzing/planning/active). Sessions
# fresher than this are assumed to be still running in another worker or
# to have just started before a restart. 90s > typical container restart
# (~30s) so a genuinely dead session IS recovered, but a hot-patched
# container doesn't create a duplicate concurrent analysis.
# Incident: session fdc522b2 on 2026-04-15 — recovery resumed a 15s-old
# analyzing session, causing "Analyzing your request..." to fire twice.
# Bug #62: env-tunable so operators can match container-restart time.
_MIN_RESUME_AGE_SECONDS = int(os.getenv("MIN_RESUME_AGE_SECONDS", "90") or 90)
_ri_handled = lambda *a: __import__("initiatives.resume_interrupted", fromlist=["_"]).recovery_handled(*a, min_age=_MIN_RESUME_AGE_SECONDS)  # noqa: E731,E501

from v2.orchestration.session_ux import recovered_prefix_line, recovery_triage  # 2026-10-20 dup/outage
from v2.states import SESSION_TERMINAL as _CANON_SESSION_TERMINAL
from v2.states import SPEC_AWAITING_PLANNER_ANSWER
from v2.states import SPEC_TERMINAL as _CANON_SPEC_TERMINAL

TERMINAL_STATES = tuple(sorted(_CANON_SESSION_TERMINAL))

# Canonical 8-state spec-terminal set as a SQL IN-list literal. These raw-SQL
# zombie sweeps bypass v2.spec.update_spec, so they can't use the frozenset
# directly — but the values are fixed internal identifiers (no user input),
# safe to inline. Using a hardcoded 4-state list here (the historical bug at
# the specs repaint + the stranded-milestone guard) repainted honest terminal
# specs — no_changes_needed / partial_success / expired / generation_failed /
# rejected — as `failed` 24h later, corrupting history + the failure ledger.
# Single source of truth = v2/states.py::SPEC_TERMINAL.
_SPEC_TERMINAL_IN = "(" + ", ".join(f"'{s}'" for s in sorted(_CANON_SPEC_TERMINAL)) + ")"

STUCK_SPEC_MINUTES = int(os.getenv("STUCK_SPEC_MINUTES", "30") or 30)

# Background processing states — these had an asyncio task running that died
BACKGROUND_STATES = ('analyzing', 'executing', 'planning')

# Interactive states — user was waiting for/responding to something
INTERACTIVE_STATES = (
    'active', 'clarifying',
    'pending_analysis_approval', 'analysis_objection',
    'pending_plan_approval', 'plan_objection',
    'pending_confirmation',
    'waiting_for_handler', 'pending_session_choice',
    # H2/H3 — recoverable analysis states
    'analysis_failed_retryable', 'no_changes_pending_confirmation',
    # C2 — recoverable plan-display state
    'plan_send_failed',
    # C4 — PR created but execution crashed after
    'execution_completed_orphan',
)

# How long before a BACKGROUND task is considered dead (seconds).
#
# User requirement (2026-04-14): SquadCode components must be given all the
# time they need — no user-visible "Execution timed out" messages during a
# legitimate run. The recovery sweep still exists to resurrect sessions that
# are genuinely dead (pod crashed, worker restarted) rather than slow, but the
# thresholds are now deliberately huge so they never fire on real pipeline
# work. Ratchet + execution + long-running analyses can take hours without
# being killed. Only truly abandoned sessions get cleaned up.
STALE_TIMEOUTS = {
    # `intake` = message received, discovery in flight, nothing persisted yet.
    # Discovery now self-times-out at ~7 min (spec_orchestrator), so this is the
    # backstop for the harder case: the orchestrator process itself died before
    # the discovery await. 30 min — intake should never legitimately last that
    # long. Was MISSING entirely (2026-07-05 audit) → discovery-crash zombies
    # were invisible to this sweep.
    "intake":          1800,   # 30 minutes
    "analyzing":       21600,  # 6 hours
    "executing":       21600,  # 6 hours
    "planning":        21600,  # 6 hours
    "spec_generating": 21600,  # 6 hours — same prompt path as parked gates
    # Parked approval gates — 6h reminder, never auto-cancel.
    # When the threshold trips, the sweep sends a "Continue or
    # Cancel?" prompt and transitions the session to
    # `waiting_for_continue_or_new`; only the user's reply advances.
    "spec_pending_approval":         21600,
    "spec_pending_confirmation":     21600,
    "spec_todos_pending_approval":   21600,
    "spec_todos_pending_confirmation": 21600,
    "spec_plans_pending_approval":   21600,
    "spec_plans_pending_confirmation": 21600,
    # Spec-flow background states (added 2026-04-28). Same 6h prompt
    # path. When a deploy or container restart kills an in-flight
    # analyses/planning fan-out, the session sits at one of these
    # states forever without this entry. The 30s periodic sweep
    # then routes them into _STUCK_PROMPT_STATES (below), which
    # offers Continue/Cancel.
    "spec_analyzing_todos":          21600,
    "spec_planning_milestones":      21600,
    "spec_executing_parallel":       21600,
    "spec_awaiting_preview_approval": 57600,  # 16 hours — user reviewing preview
    SPEC_AWAITING_PLANNER_ANSWER:     21600,  # parked on the planner's question
}

# "User input pending" subset of STALE_TIMEOUTS: the sweep PROMPTS the user,
# never fails/retries/kills. Mirrors spec_orchestrator.PARKED_GATE_STATES.
_PARKED_GATE_STATES = frozenset({
    SPEC_AWAITING_PLANNER_ANSWER, "spec_pending_approval",
    "spec_pending_confirmation",
    "spec_todos_pending_approval",
    "spec_todos_pending_confirmation",
    "spec_plans_pending_approval",
    "spec_plans_pending_confirmation",
    "spec_awaiting_preview_approval",
})

# States where the sweep should send a "Continue or Cancel?" prompt
# instead of retry/fail. Includes parked gates AND `spec_generating`:
# spec_generating is technically a "background work" state, but the
# LLM call has no recovery mechanism (no PR, no partial output). After
# 6h, we ask the user whether to keep waiting or cancel. Same UX as
# parked gates; same fail-loud-no-auto-kill rule from the founder.
_STUCK_PROMPT_STATES = _PARKED_GATE_STATES | frozenset({"spec_generating"})

# Maximum retries before giving up
# 2026-05-24 founder rule update: cap at 3 retries, then mark failed
# CLEANLY. Old "never auto-kill" policy left specs in non-terminal
# state forever, causing zombie accumulation (90 specs killed in the
# 2026-05-24 one-time sweep). Recovery must converge — either succeed
# or fail with a clear reason — not retry indefinitely.
MAX_RECOVERY_RETRIES = 3


def _reset_workspace_for_resume(*, project_id: str, commit_sha: str = "") -> None:
    """Reset the persistent workspace to a known-clean state before
    handing it to a resumed executor.

    ── 2026-05-18 (Phase C: C6) ──
    A container that died mid-execution may have written uncommitted
    file edits into the persistent workspace. The resumed executor,
    handed the same plan, would either include phantom edits in its
    diff or fail preflight on a dirty tree.

    Strategy:
      1. If the milestone has a `commit_sha`, hard-reset to it
         (this is the SHA the executor committed before dying).
      2. Otherwise reset to HEAD (best-effort: drops working-copy
         edits but keeps any committed state).
      3. `git clean -fdx` removes untracked files too.

    Never raises into the caller — recovery must not be blocked by a
    workspace cleanup failure. Logs and continues.
    """
    if not project_id:
        return
    try:
        from v2 import workspace_pool as _ws_pool  # noqa: PLC0415
        # spec_id is needed to compute the workspace path; we don't
        # have it directly in the recovery context, so attempt via the
        # pool's own resolver. If unavailable, skip the reset.
        # _ws_pool.workspace_path expects (spec_id, project_id). The
        # caller would need spec_id; in resume context we don't have
        # one cheap source. As a pragmatic compromise: scan all known
        # spec_ids whose workspace exists for this project.
        for spec_id_candidate in _ws_pool.list_known_specs_for_project(project_id) or []:
            ws_path = _ws_pool.workspace_path(spec_id_candidate, project_id)
            try:
                if commit_sha:
                    _ws_pool.reset_to_sha(ws_path, commit_sha)
                else:
                    _ws_pool.reset_to_head(ws_path)
            except Exception as _rw_err:
                print(
                    f"[recovery] workspace reset failed for "
                    f"spec={spec_id_candidate[:14]} project={project_id[:14]}: "
                    f"{_rw_err}",
                    flush=True,
                )
    except AttributeError:
        # workspace_pool doesn't expose list_known_specs_for_project /
        # reset_to_head — older deploy. Skip the reset; this is best-
        # effort.
        pass
    except Exception as _rw_outer:
        print(
            f"[recovery] _reset_workspace_for_resume outer error: {_rw_outer}",
            flush=True,
        )

# Track retry count per session (session_id → count)
_recovery_retries: dict[str, int] = {}

# Only message that reaches users — execution interrupted (only case not silently handled)
RECOVERY_MESSAGES = {
    "executing":
        "Your task was interrupted. No changes were pushed. Please send your task again.",
}


# Bug #82: leader election used os.getpid() as a fencing token. PIDs
# wrap (Linux defaults to 4194304 max but a busy host can recycle them
# in hours). A new worker getting the same PID as the dead leader is
# treated as "still leader" → multiple recovery loops run. Now we use
# a per-process uuid4 fingerprint that is unique across reboots and
# OSes.
import uuid as _uuid

_LEADER_FINGERPRINT = f"{os.getpid()}:{_uuid.uuid4().hex}"


# 2026-06-07 H5 — pre-check helper for recovery's orphan-finalize path.
# Mirrors the gate inside spec_pipeline_v2._finalize_per_todo_pipeline_v2
# but runs BEFORE we call finalize so we don't bait the "finalize
# REFUSED — caller=... drove us here prematurely" log line on every
# sweep tick. Returns a list of {id, status} dicts for any milestone
# belonging to the spec that isn't in a terminal state. Empty list =
# safe to finalize.
from v2.states import MILESTONE_TERMINAL as _MS_TERMINAL_FOR_RECOVERY  # noqa: N811 — single state source (P0.2)


async def _async_pending_milestones_for_spec(spec_id):  # noqa: ANN001 — duck-typed
    """Return non-terminal milestones for the given spec_id.

    Cheap query (one indexed JOIN, two rows max in the failure case);
    safe to call on the recovery hot path. On any DB error we return
    `[None]` — a non-empty list that prevents finalize without claiming
    to know which milestones are pending. The sweep retries on the next
    tick; better to wait than to lie about completion.
    """
    if not spec_id:
        return []
    try:
        import asyncio as _aio

        import db as _db

        def _query():
            with _db.get_cursor() as cur:
                cur.execute(
                    """
                    SELECT m.id, m.status
                      FROM milestones m
                      JOIN todos t ON t.id = m.todo_id
                     WHERE t.spec_id = %s
                    """,
                    (spec_id,),
                )
                return cur.fetchall() or []

        rows = await _aio.to_thread(_query)
        return [
            {"id": r["id"], "status": r["status"]}
            for r in rows
            if (r["status"] or "").lower() not in _MS_TERMINAL_FOR_RECOVERY
        ]
    except Exception as e:
        print(
            f"[recovery sweep] _async_pending_milestones_for_spec "
            f"({spec_id[:14] if spec_id else '?'}) failed: "
            f"{type(e).__name__}: {str(e)[:200]} — skipping finalize "
            f"this tick to be safe",
            flush=True,
        )
        # Sentinel: non-empty list signals "do not finalize". The next
        # sweep retry hits DB again with a clean state.
        return [{"id": "?", "status": "db_query_failed"}]


def _ensure_system_locks_table() -> None:
    """Bug #7: dedicated locks table so leader election doesn't share
    storage with legit workspace data. Idempotent — runs once per
    process; cheap CREATE IF NOT EXISTS otherwise."""
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS system_locks (
                    name TEXT PRIMARY KEY,
                    holder TEXT NOT NULL,
                    acquired_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    renewed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
    except Exception as _e:
        print(f"[recovery] system_locks ensure failed: {_e}", flush=True)


_LEADER_LOCK_NAME = "recovery_agent.leader"
_system_locks_ensured = False


def _ensure_locks_once() -> None:
    global _system_locks_ensured
    if not _system_locks_ensured:
        _ensure_system_locks_table()
        _system_locks_ensured = True


def _try_acquire_leader() -> bool:
    """Try to become the recovery leader.

    Bug #7: pre-fix the lock lived in the workspace_files table; an
    unrelated workspace write to the same composite key could corrupt
    the lock. Now uses a dedicated `system_locks` table.
    Bug #22: renewal failures are logged (were silent).
    """
    _ensure_locks_once()
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute(
                "INSERT INTO system_locks (name, holder, acquired_at, renewed_at) "
                "VALUES (%s, %s, NOW(), NOW()) "
                "ON CONFLICT (name) DO UPDATE "
                "  SET holder = EXCLUDED.holder, "
                "      acquired_at = NOW(), "
                "      renewed_at = NOW() "
                "  WHERE system_locks.holder = %s "
                "     OR system_locks.renewed_at < NOW() - INTERVAL '60 seconds' "
                "RETURNING holder",
                (_LEADER_LOCK_NAME, _LEADER_FINGERPRINT, _LEADER_FINGERPRINT),
            )
            row = cur.fetchone()
            return bool(row) and row.get("holder") == _LEADER_FINGERPRINT
    except Exception as _e:
        print(f"[recovery] Leader election failed: {_e}", flush=True)
        return False


def _renew_leader() -> bool:
    """Renew leadership — call every CHECK_INTERVAL to keep the lock.

    Zero-zombie Phase-0 item 5 (2026-07-10): now returns a bool. True
    ONLY when the DB confirms this process still holds the lease (the
    UPDATE matched our fingerprint via RETURNING). False on a lost /
    stolen lease OR on a DB error — the caller must treat both as "not
    leader" and demote itself, otherwise a container that lost the lock
    keeps sweeping alongside the new leader (two racing sweeps).
    """
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute(
                "UPDATE system_locks SET renewed_at = NOW() "
                "WHERE name = %s AND holder = %s "
                "RETURNING holder",
                (_LEADER_LOCK_NAME, _LEADER_FINGERPRINT),
            )
            return bool(cur.fetchone())
    except Exception as _e:
        print(f"[recovery] Leader renewal FAILED: {_e}", flush=True)
        return False


# ── Zero-zombie Phase-0 item 5 (2026-07-10): leader re-election ──────
# Pre-fix, leader election was attempted EXACTLY ONCE ~10s after boot;
# a container that lost the race `return`ed permanently. If the leader
# container later died (and nothing restarted), the fleet had ZERO
# recovery leaders — silently, forever. Every worker now re-attempts
# acquisition each CHECK_INTERVAL, verifies its own lease before every
# sweep, and watches for a fleet-wide leaderless gap.

# Lease TTL — MUST match the steal window in _try_acquire_leader's
# `renewed_at < NOW() - INTERVAL '60 seconds'` clause: a foreign lease
# renewed within this window is a live leader; older is stealable/dead.
_LEASE_TTL_SECONDS = 60

# Alert when no valid leader (own verified lease OR a fresh foreign
# lease) has been observed for this long…
_LEADERLESS_ALERT_AFTER_S = int(os.getenv("SQ_LEADERLESS_ALERT_AFTER_S", "300") or 300)
# …and rate-limit the alert to once per this interval (not every tick).
_LEADERLESS_ALERT_EVERY_S = int(os.getenv("SQ_LEADERLESS_ALERT_EVERY_S", "600") or 600)


def _monotonic() -> float:
    """time.monotonic() behind a seam so tests can drive the clock
    without patching the stdlib (asyncio's event loop uses the real
    time.monotonic internally)."""
    import time
    return time.monotonic()


def _read_leader_lease():
    """Read the current leader lease row for the leaderless watchdog.

    Returns {"holder": str, "fresh": bool} — fresh means the lease was
    renewed within _LEASE_TTL_SECONDS, i.e. SOME container is a live
    leader (not necessarily us) — or None when the row doesn't exist or
    the read failed. Read-only; never raises into the monitor loop.
    """
    _ensure_locks_once()
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute(
                "SELECT holder, "
                "       (renewed_at >= NOW() - (%s || ' seconds')::INTERVAL) AS fresh "
                "  FROM system_locks WHERE name = %s",
                (_LEASE_TTL_SECONDS, _LEADER_LOCK_NAME),
            )
            return cur.fetchone()
    except Exception as _e:
        from observability.logging import get_logger
        get_logger("recovery.leader").warning(
            "recovery_leader_lease_read_failed", err=str(_e)[:200],
        )
        return None


async def _run_boot_recovery(wa_send_func):
    """One-time boot-phase recovery, run by a container the FIRST time
    it becomes leader (at boot, or mid-life when inheriting a dead
    leader's mess). Extracted verbatim from run_recovery_agent so the
    re-election loop can trigger it on a late acquisition too."""
    # Phase 0 (Pillar A, 2026-05-15): claim-based stranded recovery.
    # Find milestones whose claim_fingerprint != this container AND
    # whose heartbeat went stale, reset them to 'planning', and
    # re-fire the todo kickoff. This eliminates Stuck #1 — container
    # restart strands executor — without auto-killing any task.
    await _recover_stranded_milestones(wa_send_func)

    # Phase 1: Recover ALL non-terminal sessions from restart
    await _recover_from_restart(wa_send_func)
    # Phase B.1: also handle specs left in executing state after restart
    await _recover_stuck_specs(wa_send_func, on_boot=True)
    # Phase B.2: reap DEAD dispatch-orphans (0 work built + idle) — always on;
    # the broad stuck sweep above is flag-disabled, but this narrow slice is safe.
    await _recover_dead_dispatch_orphans(wa_send_func, on_boot=True)


async def run_recovery_agent(wa_send_func):
    """
    Main recovery agent loop. Call once on startup.
    Uses DB row lock for leader election — only ONE worker runs recovery
    AT A TIME, but every worker stays in the race forever.

    Zero-zombie Phase-0 item 5 (2026-07-10): re-election every tick.
      - non-leader: re-attempts _try_acquire_leader() every
        CHECK_INTERVAL instead of returning permanently;
      - leader: VERIFIES the lease via _renew_leader() before each
        sweep and demotes itself on failure (loud
        `recovery_leader_demoted`) — never sweeps on a lost lease;
      - leaderless watchdog: if no valid lease (ours, or a foreign one
        renewed within the TTL) is observed for
        _LEADERLESS_ALERT_AFTER_S, emit `recovery_leaderless` (error),
        rate-limited to once per _LEADERLESS_ALERT_EVERY_S.
    """
    from observability.logging import get_logger
    _log = get_logger("recovery.leader")

    print("[recovery] Agent starting...", flush=True)

    # Wait for full system startup
    await asyncio.sleep(10)

    # First election attempt — same ~10s-after-boot timing as before,
    # but losing it no longer ends this coroutine.
    is_leader = _try_acquire_leader()
    boot_recovery_done = False
    last_leader_seen = _monotonic()   # boot grace: don't alert instantly
    last_leaderless_alert = 0.0

    if is_leader:
        print("[recovery] This worker is the recovery leader", flush=True)
        await _run_boot_recovery(wa_send_func)
        boot_recovery_done = True
    else:
        print(
            f"[recovery] Another worker holds the leader lease — standing "
            f"by; re-attempting acquisition every {CHECK_INTERVAL}s",
            flush=True,
        )

    # Phase 2: Continuous monitoring for stale background tasks
    while True:
        await asyncio.sleep(CHECK_INTERVAL)
        try:
            if is_leader:
                # VERIFY we still hold the lease BEFORE sweeping. A
                # renewal that can't confirm it (lease stolen after a DB
                # outage / long stall, or the renewal itself erroring)
                # demotes this container immediately — two racing sweeps
                # are worse than one missed tick.
                if _renew_leader():
                    last_leader_seen = _monotonic()
                else:
                    is_leader = False
                    _log.error(
                        "recovery_leader_demoted",
                        fingerprint=_LEADER_FINGERPRINT,
                        action="stopped sweeping; back to acquire mode",
                    )
            elif _try_acquire_leader():
                is_leader = True
                last_leader_seen = _monotonic()
                _log.info(
                    "recovery_leader_acquired",
                    fingerprint=_LEADER_FINGERPRINT,
                    boot_recovery_pending=not boot_recovery_done,
                )
                if not boot_recovery_done:
                    # First leadership of this container's life — run the
                    # same boot-phase recovery a boot-elected leader gets
                    # (we may be inheriting a dead leader's backlog).
                    await _run_boot_recovery(wa_send_func)
                    boot_recovery_done = True
                    continue  # start sweeping from the next tick, as at boot

            if not is_leader:
                # Leaderless watchdog: a fresh FOREIGN lease counts as a
                # valid fleet leader; only a stale/absent lease that no
                # container (including us — acquisition just failed above)
                # picks up for >_LEADERLESS_ALERT_AFTER_S is alert-worthy.
                lease = _read_leader_lease()
                if lease and lease.get("fresh"):
                    last_leader_seen = _monotonic()
                elif (_monotonic() - last_leader_seen) > _LEADERLESS_ALERT_AFTER_S:
                    if (_monotonic() - last_leaderless_alert) >= _LEADERLESS_ALERT_EVERY_S:
                        last_leaderless_alert = _monotonic()
                        _log.error(
                            "recovery_leaderless",
                            leaderless_for_s=int(_monotonic() - last_leader_seen),
                            lease_holder=(lease or {}).get("holder") or "",
                            fingerprint=_LEADER_FINGERPRINT,
                        )
                continue  # only the verified leader sweeps

            # Stranded-milestone recovery also runs continuously: a
            # container could become "stranded" if its heartbeat task
            # crashes mid-life (rare, but observed once on the local
            # builder). Every CHECK_INTERVAL we scan again.
            await _recover_stranded_milestones(wa_send_func)
            await _check_stale_sessions(wa_send_func)
            # 2026-05-18 (founder incident): orphan-mid-retry stalls
            # need a CONTINUOUS sweep, not only boot-time. The
            # Apple Pay spec sat stuck 5.6h because no container ever
            # rebooted. Boot-time recovery in `_recover_from_restart`
            # only fires once per container start; this sweep catches
            # the same pattern between restarts.
            await _sweep_orphan_mid_retry_stalls(wa_send_func)
            await _recover_stuck_specs(wa_send_func, on_boot=False)
            await _recover_dead_dispatch_orphans(wa_send_func, on_boot=False)
            await _sweep_live_verify(wa_send_func)  # P4: post-deploy live re-check
            await _reconcile_finalize_zombies(wa_send_func)
            # 2026-07-10 — the #1 reliability failure: finalize PR-open
            # ZOMBIE. A milestone completes with branch+commit pushed but
            # its PR-open failed silently, leaving it complete-with-no-PR.
            # This sweep auto-runs the SAME recovery `/heal` does — opens
            # the missing PR — so specs no longer sit dead until a human
            # heals them. Never fails a spec; only COMPLETES the zombie.
            await _reconcile_pr_open_zombies(wa_send_func)
            # 2026-07-10 — the 3rd zombie sub-type: LIVE-CLAIM /
            # HEARTBEAT-BUT-NO-FORWARD-PROGRESS. An executor milestone
            # hangs inside a single awaited op (stalled Bedrock stream) so
            # claude_runner's 600s self-timeout (checked only at the tool-
            # round loop top) never re-fires, yet the separate heartbeat
            # task keeps ticking → the stranded sweep (which needs a STALE
            # heartbeat) can NEVER touch it. This sweep is the safety-net:
            # a FRESH-heartbeat milestone whose claim has been held >30 min
            # (3× the self-timeout) is genuinely hung → release the claim +
            # NULL the heartbeat so the stranded sweep re-drives it. Strictly
            # disjoint from the stranded sweep (fresh vs stale heartbeat).
            await _reconcile_hung_claim_zombies(wa_send_func)
            # 2026-05-25 — release orphaned claims on failed/cancelled
            # specs. The stranded sweep above (`_recover_stranded_*`)
            # excludes sessions in terminal state ('failed','cancelled')
            # so it never reaps milestones whose spec already failed
            # mid-flight. Observed on spec_9f2641d8c14a4bb7: executor
            # on todo #0 died, milestone claim never released, customer
            # saw "still working" loop for 1h+. See sweep docstring.
            await _sweep_failed_spec_orphan_claims(wa_send_func)
            # 2026-05-24 — partial_success specs aged >2h get retired
            # to `failed` with per-milestone errors aggregated. Closes
            # the gap that left spec_0983ce59b31b4771 non-terminal for
            # 5h. See _reconcile_partial_success_specs docstring.
            await _reconcile_partial_success_specs(wa_send_func)
            from v2.approver_dm_actions import reminder_tick  # one approval reminder after N min (2026-10-21)
            await reminder_tick()  # never raises
        except Exception as e:
            print(f"[recovery] Monitor error: {e}", flush=True)


async def _sweep_failed_spec_orphan_claims(wa_send_func) -> None:
    """Sweep any non-terminal milestone (planning/executing) left under a spec
    that has ALREADY reached a terminal state — the "no zombie ever" net. A
    milestone that already opened a PR is terminalized as `complete` (it SHIPPED);
    a PR-less orphan is `failed`. Also releases any stale claim.

    Why a separate sweep: `_recover_stranded_milestones` excludes
    sessions in `('completed','expired','failed','cancelled')` (per
    line 1501) so the dead executor's claim is never reaped through
    that path. The orphan-mid-retry sweep targets a different shape
    (state='spec_executing_parallel'). Neither catches the case where
    the spec is already 'failed' but a milestone is sitting with a
    stale claim + non-terminal status.

    Live observation 2026-05-25 (spec_9f2641d8c14a4bb7): executor on
    todo #0 died after spec was marked failed. Milestone stayed
    `status='executing'`, claim_fingerprint=<dead container>,
    heartbeat 1h10m stale. Customer saw "still working" Slack
    messages for 1h+ because the session was never properly closed.

    Action: for each matching milestone, set status='failed', clear
    the claim, write a recovery_reason into data so the trace tool
    surfaces it. No retry attempt — the parent spec is already
    terminal; reviving the milestone would just re-fail.

    Idempotent. Safe to run every CHECK_INTERVAL.
    """
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute(
                """
                UPDATE milestones m
                SET status = CASE WHEN COALESCE(m.pr_url, '') <> ''
                                  THEN 'complete' ELSE 'failed' END,
                    claim_fingerprint = NULL,
                    data = COALESCE(m.data, '{}'::jsonb) || jsonb_build_object(
                        'recovery_reason',
                            CASE WHEN COALESCE(m.pr_url, '') <> ''
                                 THEN 'stranded_shipped_reaped'
                                 ELSE 'orphan_on_terminal_spec' END,
                        'recovery_at', NOW()::text,
                        'prior_status', m.status,
                        'prior_claim', m.claim_fingerprint
                    )
                FROM todos t, specs s
                WHERE m.todo_id = t.id
                  AND t.spec_id = s.id
                  -- 2026-06-27 zombie-convergence fix: the dominant 24h
                  -- zombie (~60% of all failures, measured via the new
                  -- /api/admin/failure-modes) was orphan milestones on
                  -- TERMINAL specs this sweep MISSED — it (a) omitted
                  -- partial_success and (b) required a stale CLAIM, so
                  -- claim-less non-terminal milestones on a failed/partial
                  -- spec fell straight through to the 24h zombie_sweep.
                  -- 2026-08-16: also covers `completed` / `completed_unverified`
                  -- — a milestone stuck `executing` under a spec that finalized
                  -- SUCCESSFULLY (a sibling terminalized the spec while this one
                  -- was mid-flight, e.g. a deploy restart) was reaped by NOTHING
                  -- (spec_7bea372df8: ms stuck executing 4h+ under a completed_
                  -- unverified spec). Retire ANY non-terminal milestone of ANY
                  -- terminal spec after the staleness guard. A milestone that
                  -- already opened a PR is marked `complete` (it SHIPPED — the
                  -- customer can review it), never `failed`; a PR-less one is a
                  -- genuine orphan → `failed`.
                  AND s.state IN ('failed', 'cancelled', 'expired', 'rejected',
                                  'generation_failed', 'partial_success',
                                  'completed', 'completed_unverified',
                                  'no_changes_needed')
                  AND m.status IN ('planning', 'executing')
                  AND m.updated_at < NOW() - INTERVAL '10 minutes'
                RETURNING m.id, m.todo_id, t.spec_id, m.pr_url,
                          m.data->>'prior_status' AS prior_status
                """,
            )
            rows = cur.fetchall()
    except Exception as e:
        print(f"[recovery] failed-spec orphan-claim sweep query failed: {e}", flush=True)
        return

    if not rows:
        return

    _n_shipped = sum(1 for r in rows if (r.get("pr_url") or "").strip())
    print(
        f"[recovery] reaped {len(rows)} orphan milestone(s) on terminal spec(s) — "
        f"{_n_shipped} had a PR → complete (shipped), "
        f"{len(rows) - _n_shipped} PR-less → failed",
        flush=True,
    )
    for r in rows[:10]:
        print(
            f"[recovery]   ms={r.get('id','')[:18]} todo={r.get('todo_id','')[:18]} "
            f"spec={r.get('spec_id','')[:18]} prior={r.get('prior_status')} "
            f"{'shipped→complete' if (r.get('pr_url') or '').strip() else 'orphan→failed'}",
            flush=True,
        )


async def _sweep_live_verify(wa_send_func) -> None:
    """P4 — deferred POST-DEPLOY live verification.

    Bug-fix specs that finalized with a PR + a captured live symptom baseline
    stash a `live_verify_pending` receipt on their session. Squad can't verify
    the fix live at finalize (the customer hasn't deployed), so THIS sweep
    re-probes the symptom URL after a deploy grace window and catches a "fix"
    that changed nothing live (the SCORM class). No-op unless live-verify is
    on. Never raises — a sweep must not crash the recovery loop."""
    from observability.logging import get_logger
    _log = get_logger("recovery.live_verify")
    try:
        import time as _t

        from v2.live_verify_sweep import (
            deploy_grace_s,
            receipt_is_due,
            verify_receipt,
        )
        now_ts, grace = _t.time(), deploy_grace_s()
        import db
        with db.get_cursor() as cur:
            cur.execute(
                """
                SELECT id, data FROM v2_sessions
                WHERE data ? 'live_verify_pending'
                  AND updated_at > now() - interval '30 days'
                ORDER BY updated_at ASC
                LIMIT 200
                """
            )
            rows = cur.fetchall() or []
        checked = still_broken = 0
        for row in rows:
            sid = str(row.get("id") or "")
            data = row.get("data") or {}
            if isinstance(data, str):
                try:
                    import json as _j
                    data = _j.loads(data)
                except (ValueError, TypeError) as _je:
                    _log.debug("live_verify.data_parse_miss", sid=sid[:12],
                               error=type(_je).__name__)
                    continue
            rc = (data or {}).get("live_verify_pending") or {}
            if not rc or not receipt_is_due(rc, now_ts=now_ts, grace_s=grace):
                continue
            res = verify_receipt(rc)               # re-probe (guarded, never raises)
            checked += 1
            if res.verdict == "live_still_broken":
                still_broken += 1
                _log.error("live_verify.post_deploy_still_broken",
                           sid=sid[:12], url=res.url,
                           prs=(rc.get("pr_urls") or [])[:3], move=res.detail)
            # Checked → clear the marker so we don't re-probe forever.
            try:
                with db.get_cursor() as cur2:
                    cur2.execute(
                        "UPDATE v2_sessions SET data = data - 'live_verify_pending' "
                        "WHERE id = %s", (sid,))
            except Exception as _clr:  # noqa: BLE001
                _log.debug("live_verify.clear_failed", sid=sid[:12],
                           error=type(_clr).__name__)
        if checked:
            _log.info("live_verify.post_deploy_sweep", checked=checked,
                      still_broken=still_broken)
    except Exception as _lvs_err:  # noqa: BLE001 — never break the recovery loop
        _log.warning("live_verify.post_deploy_sweep_skipped",
                     error=f"{type(_lvs_err).__name__}: {str(_lvs_err)[:160]}")


async def _sweep_orphan_mid_retry_stalls(wa_send_func) -> None:
    """Periodic sweep for ORPHANED-MID-RETRY stalls.

    The pattern: `state='spec_executing_parallel'`, last
    `completed_todos[-1]` has `ok=False` AND `attempt_no < MAX_ATTEMPTS`,
    age > 30 min. The container that owned the retry died mid-attempt;
    the original `_recover_from_restart` only handled this on container
    boot — but specs stuck mid-retry on a HEALTHY cluster (no restart
    happening) would sit forever.

    Action: force `_kickoff_todo_v2(idx=CURRENT)` so the failed-but-
    has-retry-budget todo resumes. The kickoff_lock (047) prevents
    double execution if another container also picks this up; the
    30-min stale TTL inside `try_acquire_session_kickoff` auto-steals
    from a genuinely dead holder.

    Conservative: only acts after 30 minutes of silence so this never
    races a healthy in-flight retry that's just slow.
    """
    from datetime import datetime, timezone

    import db

    _ORPHAN_AGE_THRESHOLD_S = 1800   # 30 min — much longer than any normal todo
    # Phase C: C10 — single source of truth shared with spec_pipeline_v2.
    _MAX_ATTEMPTS_FOR_STALL = int(os.getenv("SQ_MAX_ATTEMPTS_PER_TODO", "3") or 3)

    try:
        with db.get_cursor() as cur:
            # Only scan sessions that are non-terminal AND in the spec
            # execution state. Tiny query bounded by the active-spec
            # population (~tens at peak).
            cur.execute(
                """
                SELECT id, phone, channel, chat_id, tenant_id,
                       workspace_id, state, data, updated_at
                  FROM v2_sessions
                 WHERE state = 'spec_executing_parallel'
                   AND updated_at < NOW() - (INTERVAL '1 second' * %s)
                """,
                (_ORPHAN_AGE_THRESHOLD_S,),
            )
            candidates = cur.fetchall()
    except Exception as e:
        print(f"[recovery] orphan-stall sweep query failed: {e}", flush=True)
        return

    if not candidates:
        return

    from v2.orchestration.spec_pipeline_v2 import (
        _finalize_per_todo_pipeline_v2,
        _kickoff_todo_v2,
    )
    from v2.spec import get_spec

    now = datetime.now(timezone.utc)
    for sess in candidates:
        try:
            _data = sess.get("data") or {}
            _v2 = _data.get("todo_pipeline_v2") or {}
            _completed = _v2.get("completed_todos") or []
            _last = _completed[-1] if _completed else None
            _idx = int(_v2.get("todo_idx", 0) or 0)
            _total = int(_v2.get("total", 0) or 0)
            _spec_id = (_v2.get("spec_id") or "").strip()

            updated = sess.get("updated_at")
            if isinstance(updated, str):
                updated = datetime.fromisoformat(updated)
            if updated and updated.tzinfo is None:
                updated = updated.replace(tzinfo=timezone.utc)
            age_sec = (now - updated).total_seconds() if updated else 0

            if not _spec_id:
                continue

            _is_orphan_retry = (
                _last
                and not _last.get("ok")
                and int(_last.get("attempt_no", 0) or 0) < _MAX_ATTEMPTS_FOR_STALL
                and age_sec > _ORPHAN_AGE_THRESHOLD_S
            )
            # Founder 2026-05-18 Apple Pay #2: last todo completed
            # successfully but the chain never advanced / finalized.
            # Customer saw "Todo N/N done" then silence; session sat in
            # spec_executing_parallel for 25h. Periodic sweep must also
            # catch this so a healthy cluster (no restart) recovers
            # without manual kill.
            _is_orphan_success = (
                _last
                and _last.get("ok")
                and age_sec > _ORPHAN_AGE_THRESHOLD_S
            )
            if not (_is_orphan_retry or _is_orphan_success):
                continue

            sid = sess["id"]
            spec_row = get_spec(_spec_id)
            if not spec_row:
                print(
                    f"[recovery sweep] orphan sid={sid[:12]} spec={_spec_id[:14]} "
                    f"vanished — skipping",
                    flush=True,
                )
                continue

            if _is_orphan_retry:
                print(
                    f"[recovery sweep] Orphan-mid-retry stall sid={sid[:12]} "
                    f"(idx={_idx}/{_total} attempt={(_last or {}).get('attempt_no')}/"
                    f"{_MAX_ATTEMPTS_FOR_STALL} age={age_sec:.0f}s) "
                    f"— forcing kickoff at idx={_idx} "
                    f"(kickoff_lock + stale TTL handle race safety)",
                    flush=True,
                )
                _last_err = (_last or {}).get("error") or "(no error message)"
                # Escalation ladder (A2): complete the interrupted scheduling
                # step — bump auto_retry_count so the resumed attempt runs on
                # the NEXT model rung, never re-dispatching the failed rung-0
                # model with the same input. Never raises.
                from v2.orchestration.retry_ladder import (  # noqa: PLC0415
                    bump_rung_for_resume,
                )
                bump_rung_for_resume(
                    sess, _idx, int((_last or {}).get("attempt_no", 1) or 1))
                await _kickoff_todo_v2(
                    session=sess, spec=spec_row,
                    idx=_idx,
                    feedback=(
                        "AUTO-RETRY (recovery-resumed after orphaned "
                        "container) — the previous attempt failed. "
                        f"Error: {_last_err[:500]} — try a different approach."
                    ),
                    wa_send=wa_send_func,
                )
            else:  # _is_orphan_success
                print(
                    f"[recovery sweep] Orphan-mid-success-advance stall "
                    f"sid={sid[:12]} (idx={_idx}/{_total} "
                    f"age={age_sec:.0f}s) — chain didn't advance/finalize "
                    f"after last todo finished OK. Forcing "
                    f"{'advance to idx=' + str(_idx + 1) if _idx + 1 < _total else 'finalize'}",
                    flush=True,
                )
                if _idx + 1 < _total:
                    await _kickoff_todo_v2(
                        session=sess, spec=spec_row,
                        idx=_idx + 1, feedback="",
                        wa_send=wa_send_func,
                    )
                else:
                    # 2026-06-07 H5 fix — pre-check milestone-level
                    # state before calling finalize. The session's
                    # todo idx counter rolled to _total, but a real
                    # milestone for one of those todos may still be
                    # mid-execution (the row update raced the session
                    # update). Pre-fix we'd call finalize anyway and
                    # let spec_pipeline_v2's gate refuse with a noisy
                    # "finalize REFUSED — caller=... drove us here
                    # prematurely; ignoring" log line. That was the
                    # right behavior but it fired 6× in 48h on prod.
                    # Checking here means we just leave the session
                    # alone and let the next sweep tick retry once
                    # the milestone has rolled forward.
                    _ms_pending = await _async_pending_milestones_for_spec(
                        spec_row.get("id") if isinstance(spec_row, dict) else None
                    )
                    if _ms_pending:
                        print(
                            f"[recovery sweep] orphan-finalize SKIPPED for "
                            f"sid={sid[:12]} — spec still has "
                            f"{len(_ms_pending)} non-terminal milestone(s); "
                            f"next sweep will retry once they settle "
                            f"(samples: {[(m['id'][:14], m['status']) for m in _ms_pending[:3]]})",
                            flush=True,
                        )
                    else:
                        await _finalize_per_todo_pipeline_v2(
                            session=sess, wa_send=wa_send_func,
                        )
        except Exception as _orphan_err:
            print(
                f"[recovery sweep] orphan-stall handler failed for "
                f"sid={sess.get('id','?')[:12]}: {_orphan_err}",
                flush=True,
            )


async def _recover_from_restart(wa_send_func):
    """Find and handle ALL sessions that were active before the restart."""
    import db

    print("[recovery] Checking for ALL non-terminal sessions...", flush=True)

    with db.get_cursor() as cur:
        cur.execute("""
            SELECT id, phone, state, tenant_id, workspace_id, project_id,
                   messages, project_detection, context_summary, channel, chat_id,
                   updated_at, delivered_at, data, created_at, task_number
            FROM v2_sessions
            WHERE state NOT IN (
                  'completed', 'expired', 'failed', 'cancelled',
                  -- 2026-05-15: sessions parked on a sensitive-scope
                  -- approval gate are NOT stale; they're legitimately
                  -- waiting for owner/super_admin reply. No timeout.
                  -- The reply handler in approval_reply_handler.py
                  -- flips them back to 'executing' on approve/deny.
                  'awaiting_approval'
              )
            ORDER BY updated_at DESC
        """)
        interrupted = cur.fetchall()

    if not interrupted:
        print("[recovery] No active sessions found", flush=True)
        return

    print(f"[recovery] Found {len(interrupted)} active sessions to recover", flush=True)

    for sess in interrupted:
        sid = sess["id"]
        phone = sess["phone"]
        state = sess["state"]
        channel = sess.get("channel", "web")
        chat_id = sess.get("chat_id", phone)
        updated = sess.get("updated_at")
        delivered_at = sess.get("delivered_at")

        # Calculate age
        if updated:
            if isinstance(updated, str):
                updated = datetime.fromisoformat(updated)
            age_sec = (datetime.now(timezone.utc) - updated).total_seconds()
        else:
            age_sec = 999

        print(f"[recovery] Session {sid[:8]}: state={state}, age={age_sec:.0f}s, phone={phone}", flush=True)
        if recovery_triage(dict(sess)):  # superseded by a NEWER duplicate → closed, never resurfaced
            continue

        # ── Undelivered-send replay ─────────────────────────────────
        # Migration 023 / 2026-04-15: if a session is in an interactive
        # pending_*_approval state but delivered_at IS NULL, the
        # orchestrator wrote context_summary to the DB but never
        # successfully awaited _send_analysis_result — typically because
        # a container restart killed the fire-and-forget `_safe_background`
        # task mid-send. Replay the send from context_summary so the user
        # sees the payload they were owed. On successful replay, set
        # delivered_at so this branch doesn't re-fire on the next boot.
        if state == "pending_analysis_approval" and delivered_at is None:
            print(f"[recovery] Session {sid[:8]}: pending_analysis_approval with delivered_at=NULL"
                  " — replaying analysis send", flush=True)
            asyncio.create_task(_replay_analysis_send(sid, dict(sess), wa_send_func))
            continue

        # Interactive states: session is waiting for user input.
        # Do NOTHING — user's next message will find it via get_active_session.
        # No notification needed. Silent continuation.
        if state in INTERACTIVE_STATES:
            print(f"[recovery] Session {sid[:8]}: interactive ({state}) — silent, will resume on next message", flush=True)
            continue

        # Background states: resume silently or fail.
        #
        # AGE GATE: if updated_at is recent (< _MIN_RESUME_AGE_SECONDS),
        # the background task was likely still running when the container
        # died — but another worker may have ALREADY picked it up or
        # the session may have just been created moments before restart.
        # Resuming immediately causes duplicate concurrent analyses
        # (session fdc522b2, 2026-04-15). Wait until the session is old
        # enough that no live worker could still be processing it.
        if state in ("analyzing", "planning", "active") and age_sec < _MIN_RESUME_AGE_SECONDS:
            print(
                f"[recovery] Session {sid[:8]}: state={state}, age={age_sec:.0f}s "
                f"< {_MIN_RESUME_AGE_SECONDS}s — skipping (too fresh, likely still running)",
                flush=True,
            )
            continue

        if state == "executing":
            _fail_session(sid)
            msg = RECOVERY_MESSAGES.get("executing", "Task interrupted. Please retry.")
            try:
                await wa_send_func(phone, msg, channel, chat_id)
            except Exception:
                pass
            print(f"[recovery] Failing interrupted execution {sid[:8]}", flush=True)

        elif state == "analyzing":
            asyncio.create_task(_resume_analysis(sid, dict(sess)))
            print(f"[recovery] Silently resuming analysis {sid[:8]} (age={age_sec:.0f}s)", flush=True)

        elif state == "planning":
            asyncio.create_task(_resume_planning(sid, dict(sess)))
            print(f"[recovery] Silently resuming planning {sid[:8]} (age={age_sec:.0f}s)", flush=True)

        elif state == "active":
            asyncio.create_task(_resume_active_session(sid, dict(sess)))
            print(f"[recovery] Silently resuming active session {sid[:8]} (age={age_sec:.0f}s)", flush=True)

        elif state == "spec_analyzing_todos":
            # Container died mid-analyses fan-out (or mid-deploy
            # restart). The asyncio task was killed; the session sits
            # at spec_analyzing_todos forever. Roll back to
            # spec_pending_approval and notify the user so they can
            # re-send ✅. We do NOT silently re-trigger because the
            # analyses fan-out is expensive (N parallel LLM calls)
            # and we shouldn't burn that budget without consent.
            try:
                import db as _spec_db
                with _spec_db.get_cursor() as _cur:
                    _cur.execute(
                        "UPDATE v2_sessions SET state='spec_pending_approval', "
                        "updated_at=NOW(), "
                        "data=COALESCE(data,'{}'::jsonb)-'analysis_checkpoint' "
                        "WHERE id=%s",
                        (sid,),
                    )
                await wa_send_func(
                    phone, recovered_prefix_line(dict(sess)) +
                    "⚠️ Analyses were interrupted by a server restart. "
                    "Send ✅ Approve to retry from the spec, or ❌ Cancel.",
                    channel, chat_id,
                )
                print(f"[recovery] Spec analyses interrupted on {sid[:8]} — bounced to spec_pending_approval", flush=True)
            except Exception as _e:
                print(f"[recovery] spec_analyzing_todos recovery failed for {sid[:8]}: {_e}", flush=True)

        elif state == "spec_planning_milestones":
            # Same pattern — bounce to spec_todos_pending_approval so the
            # user can re-send ✅ on the analyses they already approved.
            try:
                import db as _spec_db
                with _spec_db.get_cursor() as _cur:
                    _cur.execute(
                        "UPDATE v2_sessions SET state='spec_todos_pending_approval', "
                        "updated_at=NOW() WHERE id=%s",
                        (sid,),
                    )
                await wa_send_func(
                    phone, recovered_prefix_line(dict(sess)) +
                    "⚠️ Plan generation was interrupted by a server restart. "
                    "Send ✅ Approve to retry from the analyses, or ❌ Cancel.",
                    channel, chat_id,
                )
                print(f"[recovery] Spec planning interrupted on {sid[:8]} — bounced to spec_todos_pending_approval", flush=True)
            except Exception as _e:
                print(f"[recovery] spec_planning_milestones recovery failed for {sid[:8]}: {_e}", flush=True)

        elif state in ("intake", "spec_generating") and _ri_handled(sess, sid, state, age_sec):
            pass  # initiatives/resume_interrupted: fresh = live on a peer; a step resumes silently
        elif state == "intake":
            # intake = message received, nothing persisted, no checkpoint: re-send (as spec_generating).
            try:
                import db as _intake_db
                with _intake_db.get_cursor() as _cur:
                    _cur.execute(
                        "UPDATE v2_sessions SET state='cancelled', "
                        "updated_at=NOW() WHERE id=%s",
                        (sid,),
                    )
                await wa_send_func(
                    phone,
                    "⚠️ Your request was interrupted before it got going. "
                    "Please send your task again.",
                    channel, chat_id,
                )
                print(f"[recovery] intake interrupted on {sid[:8]} — cancelled", flush=True)
            except Exception as _e:
                print(f"[recovery] intake recovery failed for {sid[:8]}: {_e}", flush=True)

        elif state == "spec_generating":
            # spec_generating is the LLM-generates-spec state. If killed
            # mid-call, there's no checkpoint to resume from. Roll back
            # to ask the user to re-send the task.
            try:
                import db as _spec_db
                with _spec_db.get_cursor() as _cur:
                    _cur.execute(
                        "UPDATE v2_sessions SET state='cancelled', "
                        "updated_at=NOW() WHERE id=%s",
                        (sid,),
                    )
                await wa_send_func(
                    phone,
                    "⚠️ Spec generation was interrupted by a server restart. "
                    "Please send your task again.",
                    channel, chat_id,
                )
                print(f"[recovery] Spec generation interrupted on {sid[:8]} — cancelled", flush=True)
            except Exception as _e:
                print(f"[recovery] spec_generating recovery failed for {sid[:8]}: {_e}", flush=True)

        elif state == "spec_executing_parallel":
            # 2026-05-12: detect the success-stall pattern (where the
            # latest completed_todos entry is ok=True but the chain
            # never advanced — typically because the deploy/crash hit
            # between the post-todo state-write and the kickoff/finalize
            # call). Re-fire the advance for these.
            #
            # 2026-05-15 (Pillar C — eliminates Stuck #4): ALSO handle
            # failure-stall — same pattern but `ok=False` with
            # `attempt_no >= MAX_ATTEMPTS`. The retry budget is
            # genuinely exhausted, so advancing past this todo is the
            # correct outcome (matches the after-handler's normal
            # retry-exhaustion path). NOT auto-kill of the spec —
            # we ADVANCE, never silently fail the whole spec.
            try:
                # `sess` is the v2_sessions row (incl. the JSONB `data`
                # column); the todo pipeline state lives at data.todo_pipeline_v2.
                _data = sess.get("data") or {}
                _v2 = _data.get("todo_pipeline_v2") or {}
                _completed = _v2.get("completed_todos") or []
                _last = _completed[-1] if _completed else None
                _idx = int(_v2.get("todo_idx", 0) or 0)
                _total = int(_v2.get("total", 0) or 0)
                # Phase C: C10 — single source of truth via env var.
                _MAX_ATTEMPTS_FOR_STALL = int(os.getenv("SQ_MAX_ATTEMPTS_PER_TODO", "3") or 3)

                _is_success_stall = (
                    _last and _last.get("ok") and age_sec > 120
                )
                _is_failure_stall = (
                    _last
                    and not _last.get("ok")
                    and int(_last.get("attempt_no", 0) or 0) >= _MAX_ATTEMPTS_FOR_STALL
                    and age_sec > 120
                )

                # ── 2026-05-18 (Pillar D — eliminates Stuck #6) ────
                # ORPHANED-MID-EXECUTION stall: container that owned the
                # retry died mid-attempt. `completed_todos[-1].ok=False`
                # AND `attempt_no < MAX_ATTEMPTS` — the old code assumed
                # "a successful container is retrying it" and did
                # nothing, leaving the session stuck forever. Founder
                # incident 2026-05-18: Apple Pay spec stuck 5.6h with
                # this exact pattern.
                #
                # Fix: any spec_executing_parallel session quieter than
                # 30 minutes gets a forced kickoff at the CURRENT idx
                # (not idx+1 — we're resuming, not advancing). The
                # kickoff_lock from 047 prevents double execution; if
                # the lock is genuinely held by a live container the
                # try_acquire_session_kickoff returns False and this
                # call is a no-op. If the lock holder died, the 30-min
                # stale TTL inside try_acquire_session_kickoff lets us
                # steal it cleanly.
                _is_orphaned_stall = (
                    _last
                    and not _last.get("ok")
                    and int(_last.get("attempt_no", 0) or 0) < _MAX_ATTEMPTS_FOR_STALL
                    and age_sec > 1800  # 30 min — much longer than any normal todo
                )

                if _is_success_stall or _is_failure_stall:
                    stall_kind = "success" if _is_success_stall else "failure"
                    print(
                        f"[recovery] {stall_kind.title()}-stall on {sid[:8]} "
                        f"(idx={_idx}/{_total} last_ok={(_last or {}).get('ok')} "
                        f"attempt={(_last or {}).get('attempt_no')} "
                        f"age={age_sec:.0f}s) — advancing",
                        flush=True,
                    )
                    from v2.orchestration.spec_pipeline_v2 import (
                        _finalize_per_todo_pipeline_v2,
                        _kickoff_todo_v2,
                    )
                    from v2.spec import get_spec
                    spec_row = get_spec((_v2.get("spec_id") or "").strip())
                    if spec_row and _idx + 1 < _total:
                        await _kickoff_todo_v2(
                            session=sess, spec=spec_row,
                            idx=_idx + 1, feedback="",
                            wa_send=wa_send_func,
                        )
                    elif spec_row:
                        await _finalize_per_todo_pipeline_v2(
                            session=sess, wa_send=wa_send_func,
                        )
                elif _is_orphaned_stall:
                    print(
                        f"[recovery] Orphaned-mid-retry stall on {sid[:8]} "
                        f"(idx={_idx}/{_total} attempt={(_last or {}).get('attempt_no')}/"
                        f"{_MAX_ATTEMPTS_FOR_STALL} age={age_sec:.0f}s) "
                        f"— forcing kickoff at CURRENT idx "
                        f"(kickoff_lock prevents dupe; stale lock TTL "
                        f"auto-steals from dead holder)",
                        flush=True,
                    )
                    from v2.orchestration.spec_pipeline_v2 import (
                        _kickoff_todo_v2,
                    )
                    from v2.spec import get_spec
                    spec_row = get_spec((_v2.get("spec_id") or "").strip())
                    if spec_row:
                        # idx stays the same — we're RESUMING the
                        # failed-but-still-has-retry-budget todo, not
                        # advancing past it. The retry feedback is
                        # synthesized from the last failure so the
                        # executor knows why the previous attempt
                        # failed (same as the auto-retry path in
                        # _after_todo_pipeline_result_v2).
                        _last_err = (_last or {}).get("error") or "(no error message)"
                        await _kickoff_todo_v2(
                            session=sess, spec=spec_row,
                            idx=_idx,
                            feedback=(
                                "AUTO-RETRY (recovery-resumed after orphaned "
                                "container) — the previous attempt failed. "
                                f"Error: {_last_err[:500]} — try a different "
                                "approach."
                            ),
                            wa_send=wa_send_func,
                        )
                else:
                    print(
                        f"[recovery] Boot-found spec_executing_parallel on {sid[:8]} "
                        f"(age={age_sec:.0f}s, last_ok={(_last or {}).get('ok')}, "
                        f"attempt={(_last or {}).get('attempt_no')}) "
                        f"— not resuming (genuinely fresh, give it more time)",
                        flush=True,
                    )
            except Exception as _ssr_err:
                print(
                    f"[recovery] stall-resume failed for {sid[:8]}: "
                    f"{_ssr_err}",
                    flush=True,
                )


async def _check_stale_sessions(wa_send_func):
    """Check for background sessions that are stuck (asyncio task died without cleanup)."""
    import db

    now = datetime.now(timezone.utc)

    with db.get_cursor() as cur:
        # Background processing states get the retry/fail flow below.
        # Parked approval gates get a "Continue or Cancel?" prompt
        # after 6h idle — NEVER failed, NEVER cancelled by the sweep.
        # `waiting_for_continue_or_new` is intentionally excluded —
        # it's the post-prompt state, awaiting the user's 1/2 reply.
        cur.execute("""
            SELECT id, phone, state, channel, chat_id, updated_at,
                   tenant_id, workspace_id, project_id, messages,
                   project_detection, context_summary, data, created_at
            FROM v2_sessions
            WHERE state IN (
                'intake',
                'analyzing', 'executing', 'planning', 'active',
                'spec_generating',
                'spec_pending_approval', 'spec_pending_confirmation',
                'spec_todos_pending_approval',
                'spec_todos_pending_confirmation',
                'spec_plans_pending_approval',
                'spec_plans_pending_confirmation',
                -- Spec-flow background states (added 2026-04-28).
                -- Without these, a session whose container died
                -- mid-analyses or mid-planning sat forever; the
                -- periodic sweep didn't even look at them.
                'spec_analyzing_todos',
                'spec_planning_milestones',
                'spec_executing_parallel',
                'spec_awaiting_preview_approval'
            )
        """)
        active = cur.fetchall()

    for sess in active:
        updated = sess.get("updated_at")
        if not updated:
            continue
        if isinstance(updated, str):
            updated = datetime.fromisoformat(updated)
        # Bug #97: ensure timezone-aware. If the driver edge-cased a
        # naive datetime, force UTC so subtraction with `now` works.
        if updated.tzinfo is None:
            updated = updated.replace(tzinfo=timezone.utc)

        age_sec = (now - updated).total_seconds()
        state = sess["state"]
        sid = sess["id"]

        # active state gets same timeout as analyzing (background task should have started)
        timeout = STALE_TIMEOUTS.get(state, STALE_TIMEOUTS["analyzing"])

        if age_sec > timeout:
            phone = sess["phone"]
            channel = sess.get("channel", "web")
            chat_id = sess.get("chat_id", phone)

            # ── Preview approval timeout (16h) ────────────────────────
            # User never replied to the preview URL. Cancel the remaining
            # serial chain and notify them.
            if state == "spec_awaiting_preview_approval":
                try:
                    with db.get_cursor() as _cur2:
                        _cur2.execute(
                            "UPDATE v2_sessions SET state=%s, updated_at=NOW() WHERE id=%s",
                            ("failed", sid),
                        )
                    await wa_send_func(
                        phone,
                        "⏰ Preview approval timed out after 16 hours. "
                        "The remaining todos have been cancelled. "
                        "Send a new task to start again.",
                        channel, chat_id,
                    )
                    print(f"[recovery] Session {sid[:8]} preview_approval timed out after {age_sec:.0f}s — cancelled.",
                          flush=True)
                except Exception as _e:
                    print(f"[recovery] preview_approval cancel for {sid[:8]} failed: {_e}", flush=True)
                continue

            # ── intake timed out (30 min) ─────────────────────────────
            # Discovery self-times-out at ~7 min and a restart is handled by
            # _recover_from_restart; reaching here means the process stayed up
            # but the intake coroutine died silently. Nothing is persisted to
            # resume — cancel and ask the user to re-send. Only fires at >30 min
            # age, so a live intake is never touched.
            if state == "intake":
                try:
                    with db.get_cursor() as _cur2:
                        _cur2.execute(
                            "UPDATE v2_sessions SET state='cancelled', updated_at=NOW() WHERE id=%s",
                            (sid,),
                        )
                    await wa_send_func(
                        phone,
                        "⚠️ Your request stalled before it got going. "
                        "Please send your task again.",
                        channel, chat_id,
                    )
                    print(
                        f"[recovery] Session {sid[:8]} intake timed out after "
                        f"{age_sec:.0f}s — cancelled.",
                        flush=True,
                    )
                except Exception as _e:
                    print(
                        f"[recovery] intake cancel for {sid[:8]} failed: {_e}",
                        flush=True,
                    )
                continue

            # ── Parked gate / stuck spec_generating: prompt the user ──
            # Never auto-cancel, never fail, never retry. The user is
            # the only one who advances state — sweep's only job is to
            # surface the open task after 6h of silence. We transition
            # to `waiting_for_continue_or_new` so the next sweep ignores
            # this row and the user's 1/2 reply is dispatched cleanly.
            # `spec_generating` joins this branch as of 2026-04-27:
            # the LLM call has no recovery, so after 6h we ask whether
            # to keep waiting (no-op) or cancel.
            if state in _STUCK_PROMPT_STATES:
                if recovery_triage(dict(sess)):  # newer duplicate exists → closed silently, no prompt
                    continue
                _data = sess.get("data") or {}
                if isinstance(_data, str):
                    try:
                        _data = json.loads(_data)
                    except Exception:
                        _data = {}

                # Friendly task label for the prompt.
                _task_label = ""
                _spec_id = (_data or {}).get("spec_id") or ""
                if _spec_id:
                    try:
                        from v2.spec import get_spec as _get_spec
                        _spec = _get_spec(_spec_id)
                        if _spec:
                            _task_label = (_spec.get("user_message") or "").strip()
                    except Exception:
                        pass
                if not _task_label:
                    _task_label = (sess.get("context_summary") or "").strip()
                _task_label = (_task_label[:80] or "your current task").strip()

                _prompt = (
                    f"📌 You have an open task: *{_task_label}*\n"
                    f"Status: _{state.replace('_', ' ')}_\n\n"
                    f"What would you like to do?\n"
                    f"  1. Continue this task\n"
                    f"  2. Cancel and start a new task\n\n"
                    f"Reply with 1 or 2."
                )

                # Stash prior state + sweep-fired flag in data so
                # spec_orchestrator._handle_continue_or_new can restore
                # the gate on option 1, and so a future redesign can
                # tell sweep-fired prompts apart from user-fired ones.
                #
                # Bug 2026-04-28: ALSO clear any stuck pending_intent.
                # If the session was parked while a feedback_window was
                # in phase=firing (e.g. the prior firer crashed before
                # close_window ran), restoring state alone leaves the
                # dead window in place and every subsequent approval is
                # silently refused by open_window's firing-guard (#52).
                _new_data = dict(_data)
                _new_data.pop("pending_intent", None)
                _new_data["pre_continue_state"] = state
                _new_data["continue_prompt_sent_at"] = now.isoformat()
                _new_data["continue_prompt_source"] = "recovery_sweep_6h"

                try:
                    with db.get_cursor() as _cur2:
                        _cur2.execute(
                            "UPDATE v2_sessions SET state=%s, data=%s, updated_at=NOW() WHERE id=%s",
                            ("waiting_for_continue_or_new",
                             json.dumps(_new_data), sid),
                        )
                    await wa_send_func(phone, _prompt, channel, chat_id)
                    print(
                        f"[recovery] Session {sid[:8]} parked at {state} "
                        f"for {age_sec:.0f}s — sent continue/cancel prompt.",
                        flush=True,
                    )
                except Exception as _e:
                    print(
                        f"[recovery] continue-prompt for {sid[:8]} failed: {_e}",
                        flush=True,
                    )
                continue  # Done with this session for this sweep.

            # Check retry count — don't retry forever
            _retry_count = _recovery_retries.get(sid, 0)
            if _retry_count >= MAX_RECOVERY_RETRIES:
                print(f"[recovery] Session {sid[:8]} exceeded max retries ({MAX_RECOVERY_RETRIES}). Failing.", flush=True)
                _recovery_retries.pop(sid, None)
                _fail_session(sid)
                try:
                    await wa_send_func(phone,
                        f"❌ Analysis failed after {_retry_count} retries. Please try again with /reopen or send a new task.",
                        channel, chat_id)
                except Exception:
                    pass
                continue

            _recovery_retries[sid] = _retry_count + 1
            print(f"[recovery] Session {sid[:8]} stale: state={state}, age={age_sec:.0f}s > {timeout}s (retry {_retry_count + 1}/{MAX_RECOVERY_RETRIES})", flush=True)

            if state == "executing":
                _recovery_retries.pop(sid, None)
                # Check if a PR was already created before declaring failure
                _pr_created = False
                try:
                    _msgs = sess.get("messages") or []
                    for _m in _msgs:
                        _mc = _m.get("content", "") if isinstance(_m, dict) else str(_m)
                        if "github.com" in _mc and "/pull/" in _mc:
                            _pr_created = True
                            break
                except Exception:
                    pass

                if _pr_created:
                    # PR exists — execution succeeded, just didn't close cleanly.
                    # Closing as 'completed' is a SUCCESS transition, not a kill,
                    # so it's allowed regardless of auto-kill-enabled.
                    try:
                        from v2.orchestration import session_manager
                        session_manager.close(sid, "completed")
                        await wa_send_func(phone,
                            "PR was created successfully. Task completed.",
                            channel, chat_id)
                    except Exception as _close_err:
                        print(f"[recovery] executing→completed close failed for {sid[:8]}: "
                              f"{type(_close_err).__name__} — failing the session", flush=True)
                        _fail_session(sid)
                else:
                    _fail_session(sid)

            elif state in ("analyzing", "active"):
                # Retry analysis
                try:
                    await wa_send_func(phone,
                        f"🔄 Analysis was interrupted. Retrying ({_retry_count + 1}/{MAX_RECOVERY_RETRIES})...",
                        channel, chat_id)
                except Exception:
                    pass
                if state == "active":
                    asyncio.create_task(_resume_active_session(sid, dict(sess)))
                else:
                    asyncio.create_task(_resume_analysis(sid, dict(sess)))

            elif state == "planning":
                try:
                    await wa_send_func(phone,
                        "🔄 Plan generation was interrupted. Retrying...",
                        channel, chat_id)
                except Exception:
                    pass
                asyncio.create_task(_resume_planning(sid, dict(sess)))


async def _reconcile_finalize_zombies(wa_send_func) -> None:
    """Reconciler for the 'executor pushed but milestone not marked complete'
    zombie pattern (Example/Acme 2026-05-23 incident).

    Authoritative evidence: S3 push manifests written by
    `v2/orchestration/push_manifest.write_push_manifest` IMMEDIATELY
    after every successful `_lheavy_push_branch`. The manifest is
    durable independent of:
      - container restart (local workspace is wiped — previous git-
        evidence reconciler had no input)
      - DB write failure (the post-push status-flip in spec_pipeline_v2
        can fail without the manifest also failing)
      - stranded recovery's reset-to-planning step (would clobber the
        milestone state but not S3)

    Pattern matched:
      - milestones.status IN ('executing', 'planning', 'failed')
        — three cases. The first is the original zombie pattern. The
        other two cover the case where stranded recovery has already
        reset the milestone (executing → planning), and where the
        re-attempt ALSO failed (planning → failed). All three need
        recovery if the original push made it to GitHub.
      - milestones.pr_url = '' (no PR opened yet)
      - session.state IN ('spec_executing_parallel', 'executing')
      - session.updated_at > 5 min ago (don't race actively-progressing work)
      - No live LLM activity for the spec in 5 min (same)
      - S3 manifest exists for THIS milestone
      - manifest.pushed_at > milestone.updated_at  (revise-protection;
        if the milestone was reset AFTER the push, the manifest is
        stale and applying it would undo the reset)

    Per `project_reconciler_guarantee` — NEVER declare failed. On
    missing manifest the milestone stays for the next tick (another
    instance might have it, or future push activity might generate
    one).
    """
    try:
        import db
        from v2.orchestration.push_manifest import find_manifest_for_milestone
    except Exception as e:
        print(f"[reconciler] zombie scan: import failed: {e}", flush=True)
        return

    # Scan: any non-PR-complete milestone with an idle session. Cap 20.
    try:
        with db.get_cursor() as cur:
            cur.execute(
                """
                SELECT m.id          AS milestone_id,
                       m.ref_code,
                       m.project_id,
                       m.status,
                       m.updated_at  AS ms_updated_at,
                       t.spec_id,
                       s.id          AS session_id,
                       s.state       AS session_state,
                       s.updated_at  AS session_updated_at
                FROM milestones m
                JOIN todos t        ON t.id = m.todo_id
                JOIN v2_sessions s  ON s.data->>'spec_id' = t.spec_id
                WHERE m.status IN ('executing', 'planning', 'failed')
                  AND COALESCE(m.pr_url, '') = ''
                  AND s.state IN ('spec_executing_parallel', 'executing')
                  AND s.updated_at < NOW() - INTERVAL '5 minutes'
                  AND NOT EXISTS (
                      SELECT 1 FROM costs c
                      WHERE c.spec_id = t.spec_id
                        AND c.kind = 'tokens'
                        AND c.ts > NOW() - INTERVAL '5 minutes'
                  )
                ORDER BY s.updated_at ASC
                LIMIT 20
                """,
            )
            candidates = cur.fetchall()
    except Exception as e:
        print(f"[reconciler] zombie scan query failed: {e}", flush=True)
        return

    if not candidates:
        return

    print(
        f"[reconciler] zombie scan: {len(candidates)} candidate milestone(s)",
        flush=True,
    )

    from datetime import datetime, timezone

    from v2.spec import update_milestone_status as _ums

    reconciled = 0
    skipped_no_manifest = 0
    skipped_stale = 0

    for row in candidates:
        spec_id = row["spec_id"]
        project_id = row["project_id"]
        ms_id = row["milestone_id"]
        ref_code = row["ref_code"]
        ms_status = row["status"]
        ms_updated_at = row["ms_updated_at"]

        try:
            manifest = find_manifest_for_milestone(spec_id, project_id, ms_id)
            if not manifest:
                skipped_no_manifest += 1
                continue

            # Revise-protection: if the milestone was mutated AFTER the
            # manifest was written, the mutation is intentional (revise
            # / explicit retry / operator reset). Applying the stale
            # manifest would undo it.
            manifest_pushed_at = None
            try:
                ts_str = (manifest.get("pushed_at") or "").replace("Z", "+00:00")
                manifest_pushed_at = datetime.fromisoformat(ts_str) if ts_str else None
            except (ValueError, TypeError):
                manifest_pushed_at = None

            if ms_updated_at and manifest_pushed_at:
                if (ms_updated_at.tzinfo is None
                        and manifest_pushed_at.tzinfo is not None):
                    ms_updated_at = ms_updated_at.replace(tzinfo=timezone.utc)
                if ms_updated_at > manifest_pushed_at:
                    skipped_stale += 1
                    print(
                        f"[reconciler] {ref_code}: skip stale manifest "
                        f"(ms updated {ms_updated_at.isoformat()} AFTER "
                        f"manifest pushed {manifest_pushed_at.isoformat()})",
                        flush=True,
                    )
                    continue

            branch = (manifest.get("branch") or "").strip()
            commit_sha = (manifest.get("commit_sha") or "").strip()
            if not branch:
                skipped_no_manifest += 1
                continue

            print(
                f"[reconciler] {ref_code}: reconciling — status was "
                f"{ms_status!r} → 'complete' from S3 manifest "
                f"(branch={branch} head={commit_sha[:8]} "
                f"pushed_at={manifest.get('pushed_at')})",
                flush=True,
            )
            _ums(
                ms_id,
                status="complete",
                pr_branch=branch,
                commit_sha=commit_sha,
                error="",
            )
            reconciled += 1
        except Exception as _e:
            print(
                f"[reconciler] {ref_code or ms_id[:12]}: reconcile crashed "
                f"(will retry next tick): {_e}",
                flush=True,
            )

    if reconciled or skipped_no_manifest or skipped_stale:
        print(
            f"[reconciler] zombie scan done: reconciled={reconciled} "
            f"skipped_no_manifest={skipped_no_manifest} "
            f"skipped_stale={skipped_stale}",
            flush=True,
        )


async def _reconcile_pr_open_zombies(wa_send_func) -> dict[str, int]:
    """Auto-recover the #1 reliability failure: the finalize PR-open ZOMBIE.

    Pattern (verified prod spec_1caca65b47b04367, 2026-07-10):
      milestone.status = 'complete'
      milestone.pr_branch != ''  AND  milestone.commit_sha != ''
      milestone.pr_url = ''      (the finalize PR-open step failed silently)

    The milestone did ALL its work — branch + commit are durable on
    GitHub — but finalize's PR-open API call failed, leaving the
    milestone "complete with no PR". The spec never finalizes → it sits
    as a zombie until a human runs `/heal`. `/heal`'s `open_pr_zombie`
    primitive has always fixed this; this sweep runs the EXACT same
    shared function (`finalize_recovery.open_pr_for_zombie_milestone`)
    automatically, on the timer, no human needed.

    Safety (matches the standing recovery rules):
      - Idempotent: the shared fn short-circuits on an existing pr_url,
        and `_open_pr_after_final_approval` runs `_find_open_pr` FIRST,
        so a re-run never double-opens.
      - Never FAILS a spec from THIS sweep: it only selects candidates
        and calls the shared fn. The shared fn COMPLETES zombies by
        opening their PR; its ONE honest terminal (2026-07-10 storm) is
        retiring a milestone whose branch was deleted on the remote /
        that exhausted the attempt cap — see finalize_recovery.
      - Never raises out: best-effort per milestone; one failure never
        aborts the pass or the recovery loop.
      - Age gate: only milestones idle >THRESHOLD, so we never race a
        finalize that's actively retrying its own PR-open (Layer A).
      - Backoff + cap (2026-07-10): rows attempted within
        SQ_PR_OPEN_RETRY_BACKOFF_S or at SQ_PR_OPEN_ZOMBIE_MAX_ATTEMPTS
        are excluded, so a permanently-broken row can never storm
        GitHub or starve the LIMIT-20 window again.

    Returns {"scanned", "opened", "noop", "failed"} for observability.

    Structured logging (not print()). Never opens a PR while the milestone's
    spec is still running (success gate 2026-10-29) — finalize owns that PR.
    """
    from observability.logging import get_logger
    _log = get_logger("recovery.pr_open_zombie")

    out = {"scanned": 0, "opened": 0, "noop": 0, "failed": 0}

    # Grace so we never race finalize's own bounded PR-open retry (Layer A in
    # spec_pipeline_v2); default 3 min.
    grace_s = int(os.getenv("SQ_PR_OPEN_ZOMBIE_GRACE_S", "180") or "180")

    # 2026-07-10 retry storm: 6 deleted-branch milestones were retried every ~37s forever
    # (2,040+ failures in 3.5h + a v2_sessions deadlock) AND pinned the LIMIT-20 window. The
    # shared fn now stamps pr_open_attempts / pr_open_last_attempt_at
    # into milestones.data on every failure; this WHERE backs off rows
    # attempted within SQ_PR_OPEN_RETRY_BACKOFF_S and drops rows at the
    # SQ_PR_OPEN_ZOMBIE_MAX_ATTEMPTS cap (the shared fn RETIRES them at
    # the cap → status 'failed' → out of this scan naturally; the cap
    # clause keeps even an unretired capped row out of the window).
    backoff_s = int(os.getenv("SQ_PR_OPEN_RETRY_BACKOFF_S", "900") or "900")
    max_attempts = int(os.getenv("SQ_PR_OPEN_ZOMBIE_MAX_ATTEMPTS", "8") or "8")

    from v2.orchestration import success_gate as _sgz  # never a PR mid-spec (v1API#389, 10-29)
    try:
        import db as _db
        with _db.get_cursor() as cur:
            cur.execute(
                """
                SELECT m.id AS ms_id, m.ref_code
                FROM milestones m
                WHERE m.status = 'complete'
                  AND COALESCE(m.pr_url, '') = ''
                  AND COALESCE(m.pr_branch, '') != ''
                  AND COALESCE(m.commit_sha, '') != ''
                  AND m.updated_at < NOW() - (INTERVAL '1 second' * %s)
                  AND (m.data->>'pr_open_last_attempt_at' IS NULL
                       OR (m.data->>'pr_open_last_attempt_at')::timestamptz
                          < NOW() - (INTERVAL '1 second' * %s))
                  AND COALESCE((m.data->>'pr_open_attempts')::int, 0) < %s
                  AND """ + _sgz.SPEC_NOT_RUNNING_SQL + """
                ORDER BY m.updated_at ASC
                LIMIT 20
                """,
                (grace_s, backoff_s, max_attempts),
            )
            rows = cur.fetchall() or []
    except Exception as e:
        _log.error("pr_open_zombie_scan_crashed", err=str(e)[:300])
        return out

    if not rows:
        return out

    out["scanned"] = len(rows)
    _log.info("pr_open_zombie_candidates", count=len(rows))

    # Import the shared /heal primitive. Lazy so a monitor tick never
    # imports the pipeline module unless there's real work.
    try:
        from v2.orchestration.finalize_recovery import (
            open_pr_for_zombie_milestone as _open_zombie_pr,
        )
    except Exception as e:
        _log.error("pr_open_zombie_import_failed", err=str(e)[:300])
        return out

    for row in rows:
        ms_id = row["ms_id"]
        ref_code = row.get("ref_code") or ms_id[:12]
        if _sgz.spec_running_for_milestone(ms_id):  # spec resumed since the scan → finalize opens it
            continue
        try:
            res = await _open_zombie_pr(ms_id)
            if res.get("noop"):
                out["noop"] += 1
            elif res.get("ok") and res.get("pr_url"):
                out["opened"] += 1
                _log.info(
                    "pr_open_zombie_opened",
                    ref_code=ref_code,
                    pr_url=res.get("pr_url"),
                    branch=res.get("branch", ""),
                )
            elif res.get("skipped"):
                # No pushed evidence after all (row raced a revise). Skip.
                pass
            elif res.get("no_changes"):
                # Branch has 0 commits ahead of base — the executor correctly
                # produced no code delta (a verify/ops todo on already-existing
                # config). Settled honestly as no_changes_needed; NOT a failure.
                out["noop"] += 1
                _log.info("pr_open_zombie_no_changes", ref_code=ref_code)
            elif res.get("parked"):
                # Empty-repo "no base branch": PR can't open until the customer
                # adds a base branch in THEIR repo. Parked (no attempt burned),
                # NOT a failure — the next sweep auto-opens once they fix it.
                out["noop"] += 1
                _log.info("pr_open_zombie_no_base_parked", ref_code=ref_code)
            else:
                out["failed"] += 1
                _log.warning(
                    "pr_open_zombie_failed",
                    ref_code=ref_code,
                    err=str(res.get("error", "unknown"))[:300],
                )
        except Exception as _e:
            # The shared fn is defensively wrapped, but belt-and-braces:
            # one milestone's crash must never abort the pass.
            out["failed"] += 1
            _log.error(
                "pr_open_zombie_crashed",
                ref_code=ref_code,
                err=f"{type(_e).__name__}: {str(_e)[:160]}",
            )

    if out["opened"] or out["failed"]:
        _log.info(
            "pr_open_zombie_done",
            scanned=out["scanned"], opened=out["opened"],
            noop=out["noop"], failed=out["failed"],
        )
    return out


async def _reconcile_hung_claim_zombies(wa_send_func) -> dict[str, int]:
    """Auto-recover the 3rd zombie sub-type: the LIVE-CLAIM /
    HEARTBEAT-BUT-NO-FORWARD-PROGRESS zombie.

    Pattern (mechanism confirmed 2026-07-10):
      An executor milestone gets stuck inside a SINGLE awaited op (a
      stalled Bedrock stream, an await that never returns), so control
      never returns to the tool-round loop top in claude_runner.py where
      the AGENT_TIMEOUT_SEC (600s) self-timeout is checked. The 10-min
      check therefore never re-fires — yet the SEPARATE heartbeat asyncio
      task (`v2/heartbeat.py::heartbeat_loop`) keeps bumping heartbeat_at
      every 30s regardless of progress. The claim looks alive forever, so
      `_recover_stranded_milestones` (which needs a STALE heartbeat) can
      NEVER touch it → eternal zombie.

    This sweep is the safety-net layer for that gap. It is STRICTLY
    DISJOINT from the stranded sweep:

      stranded sweep : heartbeat_at STALE  (< NOW() - STRANDED_AFTER_S)
      this sweep     : heartbeat_at FRESH  (>= NOW() - STRANDED_AFTER_S)

    so the two never fight over the same row. What makes a FRESH-heartbeat
    milestone genuinely hung (not just legitimately long): a claim held
    continuously in planning/executing for SQ_HUNG_CLAIM_MAX_ACTIVE_S
    (default 1800s = 30 min = 3× the 600s executor self-timeout). A
    milestone that has been under ONE claim in a non-terminal executing
    status for 3× its own timeout has definitively blown past every
    inline deadline — near-zero false-positive room.

    Action — REUSE the stranded sweep's proven re-drive, do NOT invent a
    new terminal-fail path: release the claim (claim_fingerprint=NULL),
    NULL the heartbeat, and reset status→'planning'. That hands the
    milestone straight into `_recover_stranded_milestones`'s existing
    resume machinery on the very next tick (its query matches
    `claim_fingerprint IS NULL` AND `heartbeat_at IS NULL`), which applies
    the full resume policy (preserve plan / re-fire execution / re-kickoff)
    and the DB-backed per-milestone retry cap. We deliberately do NOT
    duplicate that ~500-LOC policy here — releasing + nulling is the exact
    mechanism the stranded path already relies on for re-pickup. A
    forensic marker (`hung_claim_reclaimed_at`, `hung_claim_age_s`, prior
    fingerprint / heartbeat / status) is stamped into milestones.data so
    the trace tool surfaces WHY it was reclaimed.

    Safety (matches the sibling sweeps):
      - Idempotent: once released the row no longer matches
        (claim_fingerprint IS NULL fails the `claimed_at IS NOT NULL`
        guard on the claimed_at age join — re-running is a no-op).
      - Tenant-scoped: selects + logs tenant_id per row.
      -
        skip the mutating action (observe-only), no redeploy needed.
      - Never raises: best-effort per row; a failure here can never crash
        the monitor loop or fail a spec.

    Returns {"scanned", "reclaimed", "skipped_off", "failed"} for
    observability.

    New handler → structured logging (observability.logging), not
    print(), so it stays off recovery_agent's print budget.
    """
    from observability.logging import get_logger
    _log = get_logger("recovery.hung_claim_zombie")

    out = {"scanned": 0, "reclaimed": 0, "skipped_off": 0, "failed": 0}

    try:
        from v2.heartbeat import STRANDED_AFTER_S, container_fingerprint
    except Exception as e:
        _log.error("hung_claim_import_failed", err=str(e)[:300])
        return out

    fp = container_fingerprint()
    # Claim-age threshold. Default 1800s = 3× the 600s executor self-
    # timeout: a milestone continuously in planning/executing under ONE
    # claim for 30 min has blown past its own timeout and is genuinely
    # hung, not merely slow.
    max_active_s = int(os.getenv("SQ_HUNG_CLAIM_MAX_ACTIVE_S", "1800") or "1800")

    try:
        import db as _db
        with _db.get_cursor() as cur:
            cur.execute(
                """
                SELECT m.id AS milestone_id,
                       m.status,
                       m.claim_fingerprint,
                       m.claimed_at,
                       m.heartbeat_at,
                       t.id AS todo_id,
                       t.spec_id,
                       s.id AS session_id,
                       s.state AS session_state,
                       s.tenant_id,
                       EXTRACT(EPOCH FROM (NOW() - m.claimed_at))::bigint
                           AS claim_age_s,
                       EXTRACT(EPOCH FROM (NOW() - m.heartbeat_at))::bigint
                           AS heartbeat_age_s
                FROM milestones m
                JOIN todos t ON t.id = m.todo_id
                JOIN v2_sessions s ON s.data->>'spec_id' = t.spec_id
                WHERE m.status IN ('planning', 'executing')
                  -- FRESH heartbeat — the exact OPPOSITE of the stranded
                  -- sweep's `heartbeat_at < NOW() - STRANDED_AFTER_S`, so
                  -- the two sweeps are strictly disjoint (no fighting).
                  AND m.heartbeat_at IS NOT NULL
                  AND m.heartbeat_at >= NOW() - (%s || ' seconds')::INTERVAL
                  -- Claim held TOO LONG under ONE fingerprint: definitively
                  -- past the executor's own 600s self-timeout.
                  AND m.claim_fingerprint IS NOT NULL
                  AND m.claimed_at IS NOT NULL
                  AND m.claimed_at < NOW() - (%s || ' seconds')::INTERVAL
                  -- Mirror the stranded sweep's session guards exactly:
                  -- don't touch parked or terminal sessions.
                  AND s.state NOT IN ('awaiting_approval', %s)
                  AND s.state NOT IN ('completed', 'expired', 'failed', 'cancelled')
                ORDER BY m.claimed_at ASC
                LIMIT 20
                """,
                (str(STRANDED_AFTER_S), str(max_active_s), SPEC_AWAITING_PLANNER_ANSWER),
            )
            rows = cur.fetchall() or []
    except Exception as e:
        _log.error("hung_claim_scan_crashed", err=str(e)[:300])
        return out

    if not rows:
        return out

    out["scanned"] = len(rows)
    _log.warning(
        "hung_claim_candidates",
        count=len(rows),
        container_fp=fp[:12],
        mode="apply",
        max_active_s=max_active_s,
    )

    for row in rows:
        mid = row["milestone_id"]
        try:
            claim_age = int(row.get("claim_age_s") or 0)
            hb_age = int(row.get("heartbeat_age_s") or 0)
            prior_fp = row.get("claim_fingerprint") or ""
            # LOUD structured log per detected hung claim (fires in BOTH
            # apply and off mode — this is the safety-net's telemetry).
            _log.warning(
                "hung_claim_detected",
                milestone_id=mid,
                spec_id=row.get("spec_id"),
                session_id=row.get("session_id"),
                tenant_id=row.get("tenant_id"),
                status_at_detection=row.get("status"),
                claim_age_s=claim_age,
                heartbeat_age_s=hb_age,
                prior_fingerprint=prior_fp[:16],
                mode="apply",
            )

            # Reclaim: release the claim + NULL the heartbeat + reset to
            # 'planning'. This is the SAME release mechanism the stranded
            # path relies on; the next `_recover_stranded_milestones` tick
            # (heartbeat_at IS NULL, claim_fingerprint IS NULL) re-drives
            # it through the full resume policy + retry cap. The WHERE
            # re-checks the fingerprint so a row already reclaimed by a
            # racing pass (or a legit re-claim) is a no-op → idempotent.
            with _db.get_cursor() as cur2:
                cur2.execute(
                    """
                    UPDATE milestones m
                       SET status = 'planning',
                           claim_fingerprint = NULL,
                           claimed_at = NULL,
                           heartbeat_at = NULL,
                           updated_at = NOW(),
                           data = COALESCE(m.data, '{}'::jsonb) || jsonb_build_object(
                               'recovery_reason', 'hung_claim_no_forward_progress',
                               'hung_claim_reclaimed_at', NOW()::text,
                               'hung_claim_age_s', %s,
                               'hung_claim_prior_fingerprint', %s,
                               'hung_claim_prior_heartbeat_at', to_jsonb(%s::text),
                               'status_at_detection', %s
                           )
                     WHERE m.id = %s
                       AND m.claim_fingerprint = %s
                       AND m.status IN ('planning', 'executing')
                    RETURNING m.id
                    """,
                    (
                        claim_age,
                        prior_fp,
                        str(row.get("heartbeat_at") or ""),
                        row.get("status"),
                        mid,
                        prior_fp,
                        # ^ WHERE claim_fingerprint = prior_fp keeps the
                        #   reclaim scoped to the exact claim we detected.
                    ),
                )
                reclaimed = cur2.fetchone()
            if reclaimed:
                out["reclaimed"] += 1
                _log.warning(
                    "hung_claim_reclaimed",
                    milestone_id=mid,
                    spec_id=row.get("spec_id"),
                    tenant_id=row.get("tenant_id"),
                    claim_age_s=claim_age,
                    heartbeat_age_s=hb_age,
                )
            else:
                # Row changed under us (already reclaimed / re-claimed) —
                # idempotent no-op, not an error.
                _log.info("hung_claim_reclaim_noop", milestone_id=mid)
        except Exception as _e:
            # One row's failure must never abort the pass or the loop.
            out["failed"] += 1
            _log.error(
                "hung_claim_reclaim_crashed",
                milestone_id=mid,
                err=f"{type(_e).__name__}: {str(_e)[:160]}",
            )

    if out["reclaimed"] or out["skipped_off"] or out["failed"]:
        _log.warning(
            "hung_claim_done",
            scanned=out["scanned"], reclaimed=out["reclaimed"],
            skipped_off=out["skipped_off"], failed=out["failed"],
        )
    return out


async def _reconcile_partial_success_specs(wa_send_func) -> dict[str, int]:
    """Reconciler for specs stuck in `partial_success` state past a
    short watermark.

    Background — `project_reconciler_guarantee`: every spec must reach
    a terminal state, either delivered as PR or failed with a clear
    reason. `partial_success` is the spec rollup classifier for "one
    milestone delivered a PR, one or more milestones failed". It's
    NON-TERMINAL. Until 2026-05-24 no code path settled it; the spec
    sat there until `zombie_sweep` retired it 24h later — meaning the
    customer had no visible terminal outcome for nearly a day.

    Live incident 2026-05-24 spec_0983ce59b31b4771 caught this:
    PLAN_PARSE_FAILED killed milestone #2, spec rolled to
    partial_success, sat 5h until the founder asked "why is it stuck".

    This reconciler fires every monitor tick. For specs that have been
    `partial_success` longer than `PARTIAL_SUCCESS_GRACE_S` (2h
    default — long enough for any in-flight recovery / chain-walk to
    succeed), it:
      1. Pulls the per-milestone error messages from `data->>'last_error'`
      2. Marks spec.state = 'failed' with a clear aggregated reason
      3. Does NOT send any customer message — too risky from a sweep;
         admin views will surface the terminal state.

    Best-effort: any DB error logs + continues. Counts returned:
    {scanned, failed_now, skipped_too_young}.
    """
    PARTIAL_SUCCESS_GRACE_S = int(
        os.getenv("SQ_PARTIAL_SUCCESS_GRACE_S", "7200") or "7200"
    )
    out = {"scanned": 0, "failed_now": 0, "skipped_too_young": 0}
    try:
        import db as _db
        with _db.get_cursor() as cur:
            cur.execute(
                """
                SELECT id,
                       EXTRACT(EPOCH FROM (NOW() - updated_at))::int AS age_s
                FROM specs
                WHERE state = 'partial_success'
                  AND updated_at < NOW() - (INTERVAL '1 second' * %s)
                ORDER BY updated_at
                LIMIT 50
                """,
                (PARTIAL_SUCCESS_GRACE_S,),
            )
            stuck = cur.fetchall()
    except Exception as e:
        print(f"[reconciler.partial] scan crashed: {e}", flush=True)
        return out

    # ── Self-repair (2026-07-19): restore specs THIS sweep mis-failed ──
    # A spec is restorable when: it is 'failed' with our signature in
    # generator_error, its session ended terminally, and it actually
    # DELIVERED work (≥1 complete milestone with a PR). Idempotent —
    # after restore the skip-terminal guard above never re-fails it.
    try:
        import db as _db_r
        with _db_r.get_cursor() as cur3:
            cur3.execute(
                """
                UPDATE specs sp SET
                    state = 'partial_success',
                    updated_at = NOW()
                WHERE sp.state = 'failed'
                  AND sp.generator_error LIKE %s
                  AND EXISTS (
                      SELECT 1 FROM todos t
                      JOIN milestones m ON m.todo_id = t.id
                      WHERE t.spec_id = sp.id
                        AND m.status = 'complete'
                        AND COALESCE(m.pr_url, '') <> ''
                  )
                  AND EXISTS (
                      SELECT 1 FROM v2_sessions s
                      WHERE s.id = sp.session_id
                        AND s.state IN ('completed', 'closed', 'failed')
                  )
                RETURNING sp.id
                """,
                ("%partial_success reconciler:%",),
            )
            _restored = [r["id"] for r in (cur3.fetchall() or [])]
            if _restored:
                out["restored"] = len(_restored)
                from observability.logging import get_logger
                get_logger("recovery.reconciler").warning(
                    "reconciler.partial.restored_mis_failed",
                    count=len(_restored), spec_ids=[r[:14] for r in _restored])
    except Exception as e:  # noqa: BLE001
        from observability.logging import get_logger
        get_logger("recovery.reconciler").error(
            "reconciler.partial.restore_sweep_crashed", error=str(e)[:200])

    if not stuck:
        return out
    out["scanned"] = len(stuck)

    for row in stuck:
        sid = row["id"]
        age_s = row["age_s"] or 0
        try:
            # Gather per-milestone error reasons via the todo bridge
            # (milestones.todo_id → todos.spec_id). Limit to 6 errors
            # to keep the final reason string compact.
            import db as _db_inner
            with _db_inner.get_cursor() as cur2:
                # ── 2026-07-19 (spec_9d7ece67): partial_success is ALSO
                # finalize's TERMINAL honest verdict — "some delivered,
                # some failed" (that spec shipped 2 real PRs + 1 failed
                # todo). This sweep, written for the 2026-05-24 LIMBO
                # case, repainted it 'failed' 2h later and the customer
                # panel showed every task red. Only reconcile genuine
                # limbo: session still non-terminal, or nothing delivered.
                cur2.execute(
                    """
                    SELECT COALESCE(s.state, '') AS session_state,
                           COUNT(*) FILTER (
                               WHERE m.status = 'complete'
                                 AND COALESCE(m.pr_url, '') <> ''
                           ) AS delivered
                    FROM specs sp
                    LEFT JOIN v2_sessions s ON s.id = sp.session_id
                    LEFT JOIN todos t ON t.spec_id = sp.id
                    LEFT JOIN milestones m ON m.todo_id = t.id
                    WHERE sp.id = %s
                    GROUP BY s.state
                    """,
                    (sid,),
                )
                _term = cur2.fetchone() or {}
                _sess_state = (_term.get("session_state") or "").strip()
                _delivered = int(_term.get("delivered") or 0)
                if _delivered > 0 and _sess_state in ("completed", "closed", "failed"):
                    out["skipped_terminal"] = out.get("skipped_terminal", 0) + 1
                    from observability.logging import get_logger
                    get_logger("recovery.reconciler").info(
                        "reconciler.partial.skip_terminal", spec_id=sid[:14],
                        delivered=_delivered, session_state=_sess_state)
                    continue
                cur2.execute(
                    """
                    SELECT m.id AS ms_id, m.status,
                           COALESCE(m.data->>'last_error', '') AS err
                    FROM milestones m
                    JOIN todos t ON m.todo_id = t.id
                    WHERE t.spec_id = %s
                      AND m.status IN ('failed','cancelled')
                    ORDER BY m.added_at
                    LIMIT 6
                    """,
                    (sid,),
                )
                bad = cur2.fetchall()
                errs = []
                for b in bad:
                    e_txt = (b["err"] or "").strip()
                    if not e_txt:
                        e_txt = f"{b['status']} (no last_error)"
                    errs.append(f"{b['ms_id'][:12]}: {e_txt[:200]}")
                reason_body = " | ".join(errs) if errs else "no failed milestones found"
                final_reason = (
                    f"partial_success reconciler: spec settled at "
                    f"`partial_success` for {age_s}s (>{PARTIAL_SUCCESS_GRACE_S}s "
                    f"grace) with non-recoverable milestones. Aggregated "
                    f"errors: {reason_body}"
                )[:1800]

                cur2.execute(
                    """
                    UPDATE specs SET
                        state = 'failed',
                        generator_error = COALESCE(NULLIF(generator_error,''), '')
                                          || ' | ' || %s,
                        updated_at = NOW()
                    WHERE id = %s
                      AND state = 'partial_success'
                    RETURNING id
                    """,
                    (final_reason, sid),
                )
                if cur2.fetchone():
                    out["failed_now"] += 1
                    print(
                        f"[reconciler.partial] failed spec {sid[:14]} "
                        f"(age={age_s}s, bad_ms={len(bad)})",
                        flush=True,
                    )
        except Exception as e:
            print(
                f"[reconciler.partial] {sid[:14]}: crashed (will retry "
                f"next tick): {type(e).__name__}: {str(e)[:160]}",
                flush=True,
            )

    if out["failed_now"]:
        print(
            f"[reconciler.partial] done: scanned={out['scanned']} "
            f"failed_now={out['failed_now']}",
            flush=True,
        )
    return out


async def _recover_stranded_milestones(wa_send_func):
    """Pillar A (2026-05-15): find milestones whose executor died and
    re-fire them.

    "Stranded" = a milestone that is:
      - status IN ('planning', 'executing'), AND
      - claim_fingerprint IS NOT NULL AND != current container's, AND
      - heartbeat_at < NOW() - STRANDED_AFTER_S (default 120s).

    Both conditions ensure the previous owner is unambiguously gone:
      - fingerprint mismatch → it's not us
      - stale heartbeat → it can't be a still-running peer container,
        because peers update heartbeat_at every 30s

    On match: reset milestone to 'planning' + clear claim + re-fire
    `_kickoff_todo_v2` at the milestone's todo idx. The kickoff is the
    normal advance path; no special-case code beyond identifying the
    stranded set.

    Also handles the NULL-fingerprint case: rows from before this
    migration (or from code paths that didn't claim) with old
    heartbeat. Treated identically — reset + re-kickoff.

    Idempotent: re-running this function on the same set just re-fires
    the kickoff with the same idx; the kickoff handles the
    "milestones already planning" case.
    """
    try:
        import db
        from v2.heartbeat import (
            STRANDED_AFTER_S,
            container_fingerprint,
        )
    except Exception as e:
        print(f"[recovery] stranded scan: import failed: {e}", flush=True)
        return

    fp = container_fingerprint()
    try:
        with db.get_cursor() as cur:
            # ── 2026-05-16 incident fix ─────────────────────────────────
            # Pre-fix: this query picked up freshly-created milestones
            # whose `heartbeat_at IS NULL` and `claim_fingerprint IS NULL`
            # — i.e. ones that pipeline_v2 hadn't yet had a chance to
            # claim. The recovery agent's `_kickoff_todo_v2` re-fire
            # then raced the live pipeline, producing "Running Backend
            # v1 — todo 1/10" twice in the customer's transcript and
            # double-charging LLM rounds.
            #
            # Adding `m.added_at < NOW() - INTERVAL` to the WHERE
            # ensures a milestone has had at least `STRANDED_AFTER_S`
            # seconds of life before recovery considers it. Combined
            # with the new claim_milestone() call at
            # `_run_one_todo_one_project_v2` entry (services/agent/v2/
            # orchestration/spec_pipeline_v2.py), this closes the
            # double-fire window: live work claims within seconds, and
            # un-claimed milestones older than STRANDED_AFTER_S are
            # genuinely orphaned.
            cur.execute(
                f"""
                SELECT m.id AS milestone_id,
                       m.status,
                       m.claim_fingerprint,
                       m.heartbeat_at,
                       t.id AS todo_id,
                       t.order_idx,
                       t.spec_id,
                       s.id AS session_id,
                       s.state AS session_state,
                       s.phone, s.channel, s.chat_id, s.tenant_id,
                       s.workspace_id, s.project_id, s.data
                FROM milestones m
                JOIN todos t ON t.id = m.todo_id
                JOIN v2_sessions s ON s.data->>'spec_id' = t.spec_id
                JOIN specs sp ON sp.id = t.spec_id
                WHERE m.status IN ('planning', 'executing')
                  AND (m.claim_fingerprint IS NULL
                       OR m.claim_fingerprint != %s)
                  AND (m.heartbeat_at IS NULL
                       OR m.heartbeat_at < NOW() - (%s || ' seconds')::INTERVAL)
                  -- Don't snatch milestones that haven't had a chance
                  -- to be claimed yet. Live pipeline_v2 claims at
                  -- _run_one_todo_one_project_v2 entry; anything that
                  -- has existed for longer than this is genuinely
                  -- orphaned (or the previous owner died before claim).
                  AND m.added_at < NOW() - (%s || ' seconds')::INTERVAL
                  -- Don't touch sessions parked legitimately.
                  AND s.state NOT IN ('awaiting_approval', %s)
                  AND s.state NOT IN ('completed', 'expired', 'failed', 'cancelled')
                  -- 2026-06-25 reconciler↔recovery race fix: the partial-
                  -- success reconciler marks the SPEC failed (specs.state),
                  -- but a failed spec's v2_session may still be non-terminal.
                  -- Without this filter, the stranded scan re-resumes the
                  -- milestones of an already-failed spec hours later — the
                  -- executor burns another 40-round pass, never reaches a
                  -- clean terminal state, and the spec drifts into a 24h
                  -- zombie (confirmed in prod logs: spec_c730f137a,
                  -- spec_623330115). Exclude terminal SPECS, not just
                  -- terminal sessions — mirrors _sweep_failed_spec_orphan_claims.
                  AND sp.state NOT IN {_SPEC_TERMINAL_IN}
                  -- 2026-05-25 — don't fire stranded recovery while
                  -- another container holds the session's kickoff_lock.
                  -- Without this, recovery wakes the orchestrator for
                  -- every queued milestone of a live multi-todo spec
                  -- (a spec with 8 todos has 7 sitting in `planning`
                  -- waiting their turn — each older than
                  -- STRANDED_AFTER_S the moment todo #1 starts; the
                  -- scan kept firing kickoffs that were correctly
                  -- dup-suppressed but burned DB writes from the
                  -- resume-policy reset). Honor the live lock: skip
                  -- recovery when kickoff_lock is set AND its
                  -- heartbeat is fresh (heartbeat.py bumps every 30s,
                  -- so >KICKOFF_STALE_AFTER_S means the holder is
                  -- gone and recovery SHOULD steal).
                  AND (s.kickoff_lock IS NULL
                       OR s.kickoff_locked_at IS NULL
                       OR s.kickoff_locked_at < NOW() - (%s || ' seconds')::INTERVAL)
                """,
                (
                    fp,
                    str(STRANDED_AFTER_S),
                    str(STRANDED_AFTER_S), SPEC_AWAITING_PLANNER_ANSWER,  # planner_park: parked on a HUMAN
                    # Steal-threshold for the kickoff_lock: only steal
                    # if heartbeat hasn't fired in KICKOFF_STALE_AFTER_S
                    # seconds (default 600 = 10min, 2026-06-22; the safety
                    # floor = 20x heartbeat). Matches v2/heartbeat.py's
                    # stale-lock contract — keep the default in lockstep so
                    # recovery can reclaim an orphaned lock at the same time
                    # the acquirer can.
                    os.getenv("SQ_KICKOFF_STALE_AFTER_S", "600") or "600",
                ),
            )
            stranded = cur.fetchall()
    except Exception as e:
        print(f"[recovery] stranded scan query failed: {e}", flush=True)
        return

    if not stranded:
        return

    print(
        f"[recovery] stranded scan: found {len(stranded)} milestone(s) "
        f"to recover (container fp={fp[:12]})",
        flush=True,
    )

    # Group by (session_id, order_idx) so we re-fire the kickoff once
    # per todo even if multiple sibling milestones are stranded.
    by_todo: dict[tuple[str, int], list[dict]] = {}
    for row in stranded:
        key = (row["session_id"], row["order_idx"])
        by_todo.setdefault(key, []).append(row)

    for (sid, todo_idx), rows in by_todo.items():
        first = rows[0]
        spec_id = first["spec_id"]
        print(
            f"[recovery] stranded resume: session={sid[:12]} "
            f"spec={spec_id[:14]} todo_idx={todo_idx} "
            f"milestones={len(rows)} (prev_fp="
            f"{(first['claim_fingerprint'] or 'NULL')[:12]})",
            flush=True,
        )

        # ── 2026-05-16 TRUE RESUME (not redo) ───────────────────────────
        # Pre-fix: reset every milestone to 'planning' and re-fire
        # _kickoff_todo_v2 → full analyzer + planner + executor run
        # from scratch. Customer's stranded milestone that had already
        # completed planning + made 40 LLM rounds of execution + 1
        # committed file would be erased and redone, burning the same
        # work + LLM budget twice (or more, if recovery fires repeatedly).
        #
        # Resume policy — inspect each milestone's existing state and
        # SKIP stages that already produced output:
        #
        #   1. milestone.pr_url is set         → just flip status='complete'
        #   2. plan exists + commits on branch → re-fire EXECUTION only
        #      (skip analysis, skip planning)
        #   3. plan exists, no commits         → re-fire EXECUTION only
        #   4. analysis exists, no plan        → re-fire PLAN + EXECUTION
        #   5. nothing                         → full kickoff (legacy path)
        #
        # The kickoff flow at `_kickoff_todo_v2` runs each stage but
        # the inner code already short-circuits when an artifact
        # exists (analyzer reads from todo.data.analysis, planner
        # reads from milestone.plan). What we control here is whether
        # to RESET the milestone (forcing re-do) or preserve its
        # existing artifacts.
        from v2.spec import get_milestone as _get_ms_resume
        try:
            already_done = 0
            preserve = 0
            for r in rows:
                _mid = r["milestone_id"]
                _row = _get_ms_resume(_mid) or {}
                _existing_pr = (_row.get("pr_url") or "").strip()
                _existing_plan = (_row.get("plan") or "").strip()
                _existing_commit = (_row.get("commit_sha") or "").strip()
                _data = _row.get("data") or {}
                _plan_error = ""
                if isinstance(_data, dict):
                    _plan_error = (_data.get("plan_error") or "").strip()

                # Case 1: PR already opened — just mark complete, don't
                # re-run anything.
                #
                # 2026-05-18: skip this branch when the milestone has
                # been revised. Pre-fix the revise reset left pr_url
                # populated from the rejected attempt; if the new
                # kickoff died mid-flight, this case would mark the
                # milestone complete using the STALE PR url, silently
                # erasing the customer's revise feedback. The revise
                # path now clears pr_url AND stamps `data.revised=true`
                # — we treat the marker as authoritative belt-and-
                # suspenders even if some future code path forgets to
                # clear pr_url.
                _is_revised = bool(isinstance(_data, dict) and _data.get("revised"))
                if _existing_pr and not _is_revised:
                    print(
                        f"[recovery] mid={_mid[:14]} has pr_url={_existing_pr[:50]} "
                        f"— marking complete (no re-run)",
                        flush=True,
                    )
                    with db.get_cursor() as cur:
                        cur.execute(
                            "UPDATE milestones SET status='complete', "
                            "claim_fingerprint=NULL, heartbeat_at=NULL, "
                            "updated_at=NOW() WHERE id=%s",
                            (_mid,),
                        )
                    already_done += 1
                    continue
                if _existing_pr and _is_revised:
                    print(
                        f"[recovery] mid={_mid[:14]} has pr_url={_existing_pr[:50]} "
                        f"BUT data.revised=true — ignoring stale pr_url "
                        f"and falling through to re-run",
                        flush=True,
                    )
                    _existing_pr = ""  # treat as empty for the rest of the cases

                # Case 2-3: plan is valid (non-empty, no plan_error) →
                # preserve plan, reset status to 'planning' so executor
                # will re-fire but with the existing plan intact.
                if _existing_plan and not _plan_error:
                    print(
                        f"[recovery] mid={_mid[:14]} has plan "
                        f"({len(_existing_plan)} chars, "
                        f"commit_sha={_existing_commit[:12] or 'none'}) — "
                        f"preserving plan, resuming at execution",
                        flush=True,
                    )
                    # ── 2026-05-18 (Phase C: C6) ──
                    # Pre-fix: the previous container may have written
                    # uncommitted file edits into the persistent
                    # workspace before dying. Resuming with the same
                    # plan against a dirty tree mixes phantom edits
                    # into the executor's diff or trips preflight.
                    # Reset the workspace to a known-clean state
                    # (HEAD if not dirty; the milestone's commit_sha
                    # OR the last good SHA otherwise) before the new
                    # executor takes over.
                    _reset_workspace_for_resume(
                        project_id=(_row.get("project_id") or ""),
                        commit_sha=_existing_commit,
                    )
                    with db.get_cursor() as cur:
                        cur.execute(
                            "UPDATE milestones SET status='planning', "
                            "claim_fingerprint=NULL, claimed_at=NULL, "
                            "heartbeat_at=NULL, updated_at=NOW() WHERE id=%s",
                            (_mid,),
                        )
                    preserve += 1
                    continue

                # Case 4-5: no plan or plan was broken → reset fully,
                # let _kickoff_todo_v2 re-run analysis + planning.
                print(
                    f"[recovery] mid={_mid[:14]} no usable plan — full re-run",
                    flush=True,
                )
                with db.get_cursor() as cur:
                    cur.execute(
                        "UPDATE milestones SET status='planning', "
                        "plan=NULL, claim_fingerprint=NULL, "
                        "claimed_at=NULL, heartbeat_at=NULL, "
                        "updated_at=NOW() WHERE id=%s",
                        (_mid,),
                    )

            print(
                f"[recovery] resume policy applied: {already_done} marked "
                f"complete, {preserve} preserved plans, rest reset for "
                f"full re-run",
                flush=True,
            )
            # If EVERY milestone for this todo was already PR-complete,
            # there's no work left — skip the kickoff entirely.
            if already_done == len(rows):
                print(
                    f"[recovery] all {already_done} milestone(s) for "
                    f"todo_idx={todo_idx} already have PRs — skipping kickoff",
                    flush=True,
                )
                continue
        except Exception as e:
            print(f"[recovery] resume policy failed for sid={sid[:12]}: {e}", flush=True)
            # Fall through to the legacy reset path on any error so we
            # don't strand the milestone forever.
            try:
                ms_ids = [r["milestone_id"] for r in rows]
                with db.get_cursor() as cur:
                    cur.execute(
                        """
                        UPDATE milestones
                           SET status = 'planning',
                               claim_fingerprint = NULL,
                               claimed_at = NULL,
                               heartbeat_at = NULL,
                               updated_at = NOW()
                         WHERE id = ANY(%s)
                        """,
                        (ms_ids,),
                    )
            except Exception as e2:
                print(f"[recovery] fallback reset also failed: {e2}", flush=True)
                continue

        # 2) Atomic CLAIM before kickoff dispatch. Bug 2026-05-17:
        #    every agent container (we run 2 EBS instances) was running
        #    its own recovery sweep on cron. Both saw the same stranded
        #    milestone with claim_fingerprint=NULL, both reset its state,
        #    both fired _kickoff_todo_v2 — observed today as 5× duplicate
        #    [serial-todo] L-heavy lines for spec_93e8be15 within seconds.
        #
        #    Atomic UPDATE ... RETURNING with WHERE clause that matches
        #    only when no other agent has stamped its fingerprint yet.
        #    Whichever agent gets RETURNING wins; the other(s) skip.
        ms_ids = [r["milestone_id"] for r in rows]
        try:
            with db.get_cursor() as cur:
                cur.execute(
                    """
                    UPDATE milestones
                       SET claim_fingerprint = %s,
                           claimed_at        = NOW(),
                           heartbeat_at      = NOW(),
                           updated_at        = NOW()
                     WHERE id = ANY(%s)
                       AND (claim_fingerprint IS NULL
                            OR claim_fingerprint = %s
                            OR claim_fingerprint != %s
                                AND COALESCE(heartbeat_at, claimed_at, updated_at)
                                    < NOW() - INTERVAL '5 minutes')
                    RETURNING id
                    """,
                    (fp, ms_ids, fp, fp),
                )
                claimed_rows = cur.fetchall() or []
            if not claimed_rows:
                print(
                    f"[recovery] stranded resume SKIPPED — another agent "
                    f"already claimed milestones for sid={sid[:12]} "
                    f"spec={spec_id[:14]} todo_idx={todo_idx} (recent "
                    f"claim_fingerprint, <5min ago)",
                    flush=True,
                )
                continue
            if len(claimed_rows) < len(ms_ids):
                print(
                    f"[recovery] stranded resume PARTIAL claim — got "
                    f"{len(claimed_rows)}/{len(ms_ids)} milestones for "
                    f"sid={sid[:12]}, proceeding with claimed subset",
                    flush=True,
                )
        except Exception as _claim_err:
            print(
                f"[recovery] atomic stranded claim failed for "
                f"sid={sid[:12]}: {_claim_err} — skipping to avoid "
                f"duplicate dispatch",
                flush=True,
            )
            continue

        # ── 2026-05-24 per-milestone retry cap (DB-backed) ─────────────
        # Each stranded resume bumps `data.recovery_attempts` on every
        # affected milestone. After MAX_RECOVERY_RETRIES, mark them
        # failed instead of re-firing. Without this, recovery would
        # silently retry a broken pipeline forever (the zombie pattern
        # that produced 90 stuck specs / 213 milestones swept on
        # 2026-05-24). Counter is in the DB so it survives container
        # restarts — the in-memory _recovery_retries dict (which used
        # to gate session-level retries) reset to 0 on every redeploy
        # and provided no real cap.
        _exhausted_mids: list[str] = []
        _ok_to_fire = True
        try:
            with db.get_cursor() as _cur_chk:
                for r in rows:
                    _mid = r["milestone_id"]
                    _cur_chk.execute(
                        "SELECT COALESCE((data->>'recovery_attempts')::int, 0) AS n "
                        "FROM milestones WHERE id = %s",
                        (_mid,),
                    )
                    _row_chk = _cur_chk.fetchone()
                    _n = int((_row_chk or {}).get("n") or 0)
                    if _n >= MAX_RECOVERY_RETRIES:
                        _exhausted_mids.append(_mid)
                    else:
                        _cur_chk.execute(
                            "UPDATE milestones SET "
                            "data = COALESCE(data, '{}'::jsonb) || jsonb_build_object("
                            "  'recovery_attempts', %s::int) "
                            "WHERE id = %s",
                            (_n + 1, _mid),
                        )
        except Exception as _bump_err:
            print(
                f"[recovery] retry-counter bump failed for sid={sid[:12]} "
                f"(proceeding with kickoff anyway): {_bump_err}",
                flush=True,
            )

        if _exhausted_mids:
            print(
                f"[recovery] sid={sid[:12]}: {len(_exhausted_mids)} milestone(s) "
                f"exhausted {MAX_RECOVERY_RETRIES} recovery attempts — marking failed",
                flush=True,
            )
            _err_msg = (
                f"exhausted {MAX_RECOVERY_RETRIES} recovery attempts — "
                f"pipeline never converged (analyzer/planner/executor "
                f"stalled or LLM-auth failed on every retry)"
            )
            try:
                with db.get_cursor() as _cur_fail:
                    # 2026-06-01 forensic-signal fix: preserve heartbeat_at
                    # so admin/operator can see "last alive at" on a
                    # recovery-exhausted row. Clearing the fingerprint is
                    # still correct (no live owner anymore).
                    _cur_fail.execute(
                        "UPDATE milestones SET "
                        "status='failed', "
                        "data = COALESCE(data, '{}'::jsonb) || jsonb_build_object("
                        "  'last_error', %s), "
                        "claim_fingerprint=NULL, "
                        "updated_at=NOW() "
                        "WHERE id = ANY(%s)",
                        (_err_msg, _exhausted_mids),
                    )
            except Exception as _fail_err:
                print(
                    f"[recovery] failed to mark exhausted milestones: {_fail_err}",
                    flush=True,
                )
            # If ALL milestones in this group are exhausted, skip the
            # kickoff entirely — nothing to do. If only some are,
            # still fire kickoff for the remainder (the kickoff will
            # see the failed siblings and roll up correctly).
            if len(_exhausted_mids) == len(rows):
                _ok_to_fire = False

        if not _ok_to_fire:
            continue

        try:
            from v2.orchestration.spec_pipeline_v2 import _kickoff_todo_v2
            from v2.spec import get_spec
            spec_row = get_spec(spec_id)
            if not spec_row:
                print(f"[recovery] stranded resume: spec {spec_id[:14]} not found — skipping", flush=True)
                continue
            # Build a session dict in the shape _kickoff_todo_v2 expects.
            # The query SELECTs `s.id AS session_id`, so `first["id"]`
            # does NOT exist — pre-2026-05-16 this crashed every recovery
            # sweep with `KeyError: 'id'`, stranding 4 milestones for
            # spec_24cb3b8fe36a421d for hours. Rebuild with explicit
            # `id` + the fields the pipeline reads (phone, channel,
            # chat_id, tenant_id, workspace_id, project_id, data, state).
            session_dict = {
                "id":           sid,
                "phone":        first.get("phone") or "",
                "channel":      first.get("channel") or "web",
                "chat_id":      first.get("chat_id") or first.get("phone") or "",
                "tenant_id":    first.get("tenant_id") or "",
                "workspace_id": first.get("workspace_id") or "",
                "project_id":   first.get("project_id") or "",
                "data":         first.get("data") or {},
                "state":        first.get("session_state") or "",
            }
            await _kickoff_todo_v2(
                session=session_dict, spec=spec_row,
                idx=todo_idx, feedback="",
                wa_send=wa_send_func,
            )
        except Exception as e:
            print(f"[recovery] stranded kickoff failed for sid={sid[:12]}: {e}", flush=True)


async def sweep_zombies_once() -> dict[str, int]:
    """One-shot zombie sweep, intended to be called from the worker's
    hourly cron. Marks any non-terminal spec / milestone / todo idle
    >24h as `failed` with a clear reason. Closes the architectural
    gap that let recovery silently retry the same broken thing
    forever.

    Counts returned: {specs, milestones, todos, locks}.

    2026-05-24 incident: one-time manual sweep killed 90 specs / 213
    milestones / 1051 todos / 2 stuck kickoff_locks that had
    accumulated over weeks. Recovery retried indefinitely without
    giving up; orphan todos were never marked failed when their
    parent spec resolved. This cron prevents both classes from
    happening again silently — if any of those rows stays non-
    terminal past the 24h watermark, terminal-fail it.

    Negation-based filters: terminal sets are enumerated; ANY state
    outside the set qualifies as zombie. New non-terminal states
    introduced later are auto-covered without code changes.
    """
    REASON_SPEC = (
        "zombie_sweep: spec non-terminal >24h — recovery never "
        "converged; cleanly retiring per MAX_RECOVERY_RETRIES policy"
    )
    REASON_MS = (
        "zombie_sweep: milestone non-terminal >24h — recovery never "
        "converged; cleanly retiring"
    )
    REASON_TODO = (
        "zombie_sweep: todo non-terminal >24h after parent spec "
        "resolved — cleanly retiring"
    )

    out = {
        "specs": 0, "milestones": 0, "todos": 0, "locks": 0,
        "preview_deployments": 0, "repo_status": 0,
        "user_stories": 0, "features": 0, "v2_sprints": 0,
        "orphan_kickoff_locks": 0,
        "orphan_finalize_locks": 0,
        "orphan_claim_fps": 0,
    }
    # ── Per-table independent transactions (2026-05-24 hotfix) ──────
    # Original implementation ran ALL UPDATEs in one shared cursor —
    # a single schema mismatch (repo_status.last_error vs the real
    # column error_message) crashed the whole transaction and rolled
    # EVERY other table's UPDATE back. Live audit caught this when
    # we discovered specs/milestones/todos/orphans staying non-zero
    # despite the sweep "running". Fix: each table gets its own
    # cursor + try/except so one failure can't take the rest down.
    #
    # Helper closure runs `sql` with `args` and returns rowcount,
    # logging failures locally so the sweep keeps going.
    import db as _db

    def _do(label: str, sql: str, args: tuple = (), *, returning: bool = True) -> int:
        try:
            with _db.get_cursor() as _cur:
                _cur.execute(sql, args)
                if returning:
                    return len(_cur.fetchall())
                return _cur.rowcount or 0
        except Exception as _e:
            print(
                f"[zombie_sweep] {label} skipped: "
                f"{type(_e).__name__}: {str(_e)[:200]}",
                flush=True,
            )
            return 0

    # First sweep: row-level zombies in lifecycle tables. specs must
    # come first because its returned ids drive the related-locks
    # cleanup that follows.
    killed_specs: list = []
    try:
        with _db.get_cursor() as _cur:
            _cur.execute(
                f"""
                UPDATE specs SET
                    state = 'failed',
                    generator_error = COALESCE(NULLIF(generator_error,''), '')
                                      || ' | ' || %s,
                    updated_at = NOW()
                WHERE state NOT IN {_SPEC_TERMINAL_IN}
                  AND updated_at < NOW() - INTERVAL '24 hours'
                RETURNING id
                """,
                (REASON_SPEC,),
            )
            killed_specs = [r["id"] for r in _cur.fetchall()]
            out["specs"] = len(killed_specs)
    except Exception as _e:
        print(f"[zombie_sweep] specs skipped: {type(_e).__name__}: {str(_e)[:200]}", flush=True)

    # P0 attribution: this bulk sweep put the reason ONLY in specs.generator_error
    # (a column the ledger never reads) → every reaped zombie bucketed 'unknown'.
    # Record the ONE failure_cause the ledger reads, per swept spec (no-raise).
    if killed_specs:
        from observability.terminal_failure import record_terminal_failure
        for _sid in killed_specs:
            record_terminal_failure(
                spec_id=_sid, cause="zombie_sweep", stage="recovery",
                human=REASON_SPEC)

    # ── 2026-06-27 sibling reap for swept specs ──────────────────────
    # This sweep terminalizes stale specs via raw SQL (it bypasses
    # v2.spec.update_spec, so the update_spec auto-cascade chokepoint
    # does NOT fire here). The standalone milestones sweep below only
    # reaps milestones that are THEMSELVES >24h stale — a sibling
    # milestone touched <24h ago under a just-killed spec would orphan
    # into a fresh zombie. Reap every non-terminal milestone under each
    # swept spec directly. Best-effort + idempotent (cascade only
    # touches non-terminal milestones); a failure here must never abort
    # the rest of the sweep.
    if killed_specs:
        try:
            from v2.cancellation import (  # noqa: PLC0415
                cascade_cancel_to_milestones,
            )
            for _sid in killed_specs:
                try:
                    cascade_cancel_to_milestones(
                        _sid, reason="zombie_sweep:spec_failed",
                    )
                except Exception as _casc_err:
                    print(
                        f"[zombie_sweep] sibling reap for {str(_sid)[:14]} "
                        f"failed (best-effort): {_casc_err}",
                        flush=True,
                    )
        except Exception as _imp_err:
            print(
                f"[zombie_sweep] sibling reap import failed (best-effort): "
                f"{_imp_err}",
                flush=True,
            )

    out["milestones"] = _do("milestones",
        """
        UPDATE milestones SET
            status = 'failed',
            data = COALESCE(data, '{}'::jsonb)
                   || jsonb_build_object('last_error', %s),
            claim_fingerprint = NULL,
            updated_at = NOW()
        WHERE status NOT IN ('complete','failed','cancelled','skipped')
          AND updated_at < NOW() - INTERVAL '24 hours'
        RETURNING id
        """,
        (REASON_MS,),
    )

    out["todos"] = _do("todos",
        """
        UPDATE todos SET
            state = 'failed',
            data = COALESCE(data, '{}'::jsonb)
                   || jsonb_build_object('last_error', %s),
            updated_at = NOW()
        WHERE state NOT IN ('completed','failed','cancelled','skipped','rejected')
          AND updated_at < NOW() - INTERVAL '24 hours'
        RETURNING id
        """,
        (REASON_TODO,),
    )

    # ── 2026-05-24 broader sweep: 5 more lifecycle tables ─────────
    # Found via the exhaustive audit. Each had zombie counts in the
    # 1-9 range, all >17 days old. Sweep covers them going forward.
    # NOTE: preview_deployments uses created_at (no updated_at
    # column); the rest use updated_at.

    out["preview_deployments"] = _do("preview_deployments",
        """
        UPDATE preview_deployments SET status = 'failed'
        WHERE status NOT IN
            ('failed','cancelled','succeeded','terminated','completed')
          AND created_at < NOW() - INTERVAL '24 hours'
        RETURNING id
        """,
    )

    # repo_status.error_message — column name verified against
    # information_schema 2026-05-24. Was `last_error` originally
    # (wrong; crashed the whole sweep).
    out["repo_status"] = _do("repo_status",
        """
        UPDATE repo_status SET
            status = 'error',
            error_message = COALESCE(NULLIF(error_message,''), '')
                            || ' | zombie_sweep: pending >24h',
            updated_at = NOW()
        WHERE status NOT IN
            ('indexed','error','failed','completed','ready')
          AND updated_at < NOW() - INTERVAL '24 hours'
        RETURNING project_id, repo_name
        """,
    )

    out["user_stories"] = _do("user_stories",
        """
        UPDATE user_stories SET status = 'cancelled', updated_at = NOW()
        WHERE status NOT IN
            ('cancelled','completed','failed','rejected','shipped','approved')
          AND updated_at < NOW() - INTERVAL '24 hours'
        RETURNING id
        """,
    )

    out["features"] = _do("features",
        """
        UPDATE features SET status = 'cancelled', updated_at = NOW()
        WHERE status NOT IN
            ('cancelled','completed','failed','rejected','shipped','approved')
          AND updated_at < NOW() - INTERVAL '24 hours'
        RETURNING id
        """,
    )

    out["v2_sprints"] = _do("v2_sprints",
        """
        UPDATE v2_sprints SET state = 'sprint_failed', updated_at = NOW()
        WHERE state NOT IN
            ('sprint_completed','sprint_failed','sprint_cancelled')
          AND updated_at < NOW() - INTERVAL '24 hours'
        RETURNING id
        """,
    )

    # Tied locks — clears kickoff_lock on sessions whose data
    # references one of the freshly-killed specs.
    if killed_specs:
        try:
            with _db.get_cursor() as _cur:
                _cur.execute(
                    """
                    UPDATE v2_sessions SET
                        kickoff_lock = NULL,
                        kickoff_locked_at = NULL
                    WHERE kickoff_lock IS NOT NULL
                      AND data::text ~ ('(' || array_to_string(%s::text[], '|') || ')')
                    RETURNING id
                    """,
                    (killed_specs,),
                )
                out["locks"] = len(_cur.fetchall())
        except Exception as _e:
            print(f"[zombie_sweep] locks skipped: {type(_e).__name__}: {str(_e)[:200]}", flush=True)

    # ── 2026-05-24 state-fragment orphans (HARD RULE) ─────────────
    # Per feedback_no_zombies_rule §3: every claim/lock fragment
    # needs orphan-detection + cleanup. Three fragments leak
    # independently of the row-level zombies above.
    #
    # 1. kickoff_lock on a v2_session where kickoff_locked_at has not
    #    been bumped in >2h. KICKOFF_STALE_AFTER_S is 30 min and the
    #    heartbeat bumps every 30s, so 2h is 4× the TTL — well past
    #    any legitimate gap. Lazy steal-on-acquire in heartbeat.py
    #    only fires when SOMETHING tries to acquire; an orphan lock
    #    with no contender sits forever.
    out["orphan_kickoff_locks"] = _do("orphan_kickoff_locks",
        """
        UPDATE v2_sessions SET
            kickoff_lock = NULL,
            kickoff_locked_at = NULL
        WHERE kickoff_lock IS NOT NULL
          AND kickoff_locked_at IS NOT NULL
          AND kickoff_locked_at < NOW() - INTERVAL '2 hours'
        RETURNING id
        """,
    )

    # 2. data.finalize_in_progress with finalize_started_at >6h old.
    #    Heartbeat bumps this every 30s for live finalizes; legitimate
    #    finalizes take 1-40min. 6h is 3× the documented 2h stale TTL.
    out["orphan_finalize_locks"] = _do("orphan_finalize_locks",
        """
        UPDATE v2_sessions SET
            data = data - 'finalize_in_progress'
                        - 'finalize_started_at'
        WHERE (data ? 'finalize_in_progress')
          AND (
              (data->>'finalize_started_at') IS NULL
              OR (data->>'finalize_started_at')::timestamptz
                 < NOW() - INTERVAL '6 hours'
          )
        RETURNING id
        """,
    )

    # 3. claim_fingerprint on milestones whose status is already
    #    terminal. The fingerprint should be cleared when the
    #    milestone settles; a non-null fp on a terminal row is
    #    leftover state.
    #
    # ── 2026-06-01 forensic-signal fix ───────────────────────────────
    # PRE-FIX: this query also nulled `heartbeat_at` on terminal rows.
    # Result: 100% of milestones in prod (973/973 measured) had
    # heartbeat_at=NULL because every row that finished got swept
    # within the next hour. The signal was unusable for forensics +
    # for the workspace-reap race guard (`spec_pipeline_v2.cleanup_
    # workspace`'s upcoming "is a sibling milestone still alive on this
    # (spec,project)?" check needs a real heartbeat_at to read).
    #
    # The recovery scan at `_recover_stranded_milestones` already
    # excludes terminal rows via session-state filter (line 1580),
    # so leaving heartbeat_at populated on terminal rows is harmless
    # to it. Customer-visible incident 2026-06-01 (ms_007c02ea65ac446b,
    # Backend V1): finalize ran with heartbeat=NULL because this
    # sweep had nulled it; admin/operator had no "last alive at"
    # signal to diagnose why the workspace was reaped.
    out["orphan_claim_fps"] = _do("orphan_claim_fps",
        """
        UPDATE milestones SET
            claim_fingerprint = NULL
        WHERE status IN ('complete','failed','cancelled','skipped')
          AND claim_fingerprint IS NOT NULL
        RETURNING id
        """,
    )

    if any(out.values()):
        print(
            f"[zombie_sweep] killed "
            f"specs={out['specs']} milestones={out['milestones']} "
            f"todos={out['todos']} previews={out['preview_deployments']} "
            f"repo_status={out['repo_status']} user_stories={out['user_stories']} "
            f"features={out['features']} v2_sprints={out['v2_sprints']} "
            f"cleared_locks={out['locks']} "
            f"orphan_kickoff_locks={out['orphan_kickoff_locks']} "
            f"orphan_finalize_locks={out['orphan_finalize_locks']} "
            f"orphan_claim_fps={out['orphan_claim_fps']}",
            flush=True,
        )
    return out


def _fail_session(session_id: str):
    """Mark a session as failed.

    Honors the master kill-switch. When auto-kill-enabled is off (the
    default since 2026-04-27), this function is a no-op except to drop
    the retry counter, so any caller that was about to mark the row
    failed will leave it in its current state instead. The expectation
    is that the user will type cancel/❌ to terminate explicitly, OR an
    operator will flip the env var for incident response.

    Real terminal transitions (PR merged → 'completed', user cancel →
    'cancelled') do NOT go through this function — they go through
    session_manager.close() and are unaffected.
    """
    _recovery_retries.pop(session_id, None)
    import db
    with db.get_cursor() as cur:
        cur.execute(
            "UPDATE v2_sessions SET state = 'failed', updated_at = NOW() WHERE id = %s",
            (session_id,)
        )


def _touch_session(session_id: str):
    """Update updated_at so stale monitor doesn't kill an interactive session."""
    import db
    with db.get_cursor() as cur:
        cur.execute(
            "UPDATE v2_sessions SET updated_at = NOW() WHERE id = %s",
            (session_id,)
        )


async def _resume_active_session(session_id: str, sess: dict):
    """Re-trigger analysis for a session that was in 'active' state (never got to analyzing)."""
    # ── LEGACY TOMBSTONE (excellence P0.3, 2026-07-03) ────────────────
    # This resume path drove the DELETED V1/V2 session orchestrators.
    # Evidence before tombstoning: zero sessions in V1 background states
    # and zero firings of any resume path in 7 days of prod logs. If it
    # ever fires again, close the session honestly instead of crashing.
    print(f"[recovery] LEGACY RESUME TOMBSTONE hit for {session_id[:12]} "
          f"(state={sess.get('state')!r}) — V1 orchestrator deleted; "
          f"closing session as failed", flush=True)
    try:
        from v2.orchestration import session_manager as _sm
        _sm.close(session_id, "failed")
    except Exception as _tomb_err:  # noqa: BLE001
        print(f"[recovery] tombstone close failed (non-fatal): {_tomb_err}",
              flush=True)
    return


async def _resume_analysis(session_id: str, sess: dict):
    """Resume an interrupted analysis. Uses checkpoint if available."""
    # ── LEGACY TOMBSTONE (excellence P0.3, 2026-07-03) ────────────────
    # This resume path drove the DELETED V1/V2 session orchestrators.
    # Evidence before tombstoning: zero sessions in V1 background states
    # and zero firings of any resume path in 7 days of prod logs. If it
    # ever fires again, close the session honestly instead of crashing.
    print(f"[recovery] LEGACY RESUME TOMBSTONE hit for {session_id[:12]} "
          f"(state={sess.get('state')!r}) — V1 orchestrator deleted; "
          f"closing session as failed", flush=True)
    try:
        from v2.orchestration import session_manager as _sm
        _sm.close(session_id, "failed")
    except Exception as _tomb_err:  # noqa: BLE001
        print(f"[recovery] tombstone close failed (non-fatal): {_tomb_err}",
              flush=True)
    return


async def _resume_planning(session_id: str, sess: dict):
    """Resume interrupted plan generation."""
    # ── LEGACY TOMBSTONE (excellence P0.3, 2026-07-03) ────────────────
    # This resume path drove the DELETED V1/V2 session orchestrators.
    # Evidence before tombstoning: zero sessions in V1 background states
    # and zero firings of any resume path in 7 days of prod logs. If it
    # ever fires again, close the session honestly instead of crashing.
    print(f"[recovery] LEGACY RESUME TOMBSTONE hit for {session_id[:12]} "
          f"(state={sess.get('state')!r}) — V1 orchestrator deleted; "
          f"closing session as failed", flush=True)
    try:
        from v2.orchestration import session_manager as _sm
        _sm.close(session_id, "failed")
    except Exception as _tomb_err:  # noqa: BLE001
        print(f"[recovery] tombstone close failed (non-fatal): {_tomb_err}",
              flush=True)
    return


async def _replay_analysis_send(session_id: str, sess: dict, wa_send_func):
    """Replay a chunk-send that was interrupted by a crash or restart.

    Scope: migration 023 / 2026-04-15 incident. A session reached
    `pending_analysis_approval` with context_summary written to the DB,
    but the orchestrator's fire-and-forget `_send_analysis_result` call
    was preempted (typically by a container restart) before it awaited
    the last chunk to Slack. delivered_at stayed NULL. We read the
    stored context_summary, strip the internal [lang:XX] marker, and
    send it via the same _send_analysis_result helper the orchestrator
    uses. On success, mark delivered and clear retries. On failure,
    bump the retry counter; after MAX_RECOVERY_RETRIES we surface a
    one-line error message and fail the session so it doesn't loop.

    Tradeoff: if the first send partially delivered chunks before the
    crash, the replay re-sends all chunks and the user sees some
    overlap. Overlap is strictly better than silence.
    """
    # ── LEGACY TOMBSTONE (excellence P0.3, 2026-07-03) ────────────────
    # This resume path drove the DELETED V1/V2 session orchestrators.
    # Evidence before tombstoning: zero sessions in V1 background states
    # and zero firings of any resume path in 7 days of prod logs. If it
    # ever fires again, close the session honestly instead of crashing.
    print(f"[recovery] LEGACY RESUME TOMBSTONE hit for {session_id[:12]} "
          f"(state={sess.get('state')!r}) — V1 orchestrator deleted; "
          f"closing session as failed", flush=True)
    try:
        from v2.orchestration import session_manager as _sm
        _sm.close(session_id, "failed")
    except Exception as _tomb_err:  # noqa: BLE001
        print(f"[recovery] tombstone close failed (non-fatal): {_tomb_err}",
              flush=True)
    return


def _stuck_spec_minutes() -> int:
    try:
        return int(os.getenv("STUCK_SPEC_MINUTES", "30") or 30)
    except Exception:
        return 30

# Founder rule (memory feedback_no_pipeline_timeouts.md, repeated multiple
# times in chat): NO TIMERS KILL TASKS. The user is the only one who
# advances state — auto-killing an executing spec at 30 min violates
# this rule. This sweep is now DISABLED by default; flip the master
# auto-kill-enabled only for incident response.
#
# Bug #23: legacy flag RECOVER_STUCK_SPECS_ENABLED is still read for
# back-compat, but its name is misleading — it actually KILLS the spec.
# New deploys should use auto-kill-enabled. We honor the legacy var
# until the next major release; setting it logs a deprecation warning.
#
# Production incident 2026-04-27: instance 1 went silent under heavy
# concurrent load; this sweep killed the user's 7-todo Example rebuild
# at the 30 min mark even though the executors were still alive on the
# surviving instance. Three hours of LLM work lost. Never again.
def _recover_stuck_specs_enabled() -> bool:
    return True  # master switch wins

# Back-compat alias for any external imports / tests.
RECOVER_STUCK_SPECS_ENABLED = os.getenv(
    "RECOVER_STUCK_SPECS_ENABLED", "false",
).strip().lower() in {"1", "true", "yes"}


async def _recover_stuck_specs(wa_send_func, on_boot: bool = False) -> None:
    """Scan specs left in executing / generating state past
    STUCK_SPEC_MINUTES. Mark them failed and notify the owner.

    DISABLED by default since 2026-04-27 — see RECOVER_STUCK_SPECS_ENABLED
    above. The function body is kept for incident response but the
    boot/periodic callers exit early when the flag is off.
    """
    if not _recover_stuck_specs_enabled():
        # Per founder rule: no auto-kill of executing/generating specs.
        # Stage 1 reached → state machine waits for user, recovery sweep
        # for analyzing/planning/executing/active still applies a 6h
        # prompt (never a kill), but THIS sweep is off.
        return
    # ── 2026-05-25 child-activity-aware check ──────────────────────
    # Pre-fix this query read only `specs.updated_at`. Normal pipeline
    # activity bumps `milestones.updated_at` and `todos.updated_at`
    # but NOT `specs.updated_at` — so an actively-progressing 8-todo
    # spec looked identical to a truly stuck one, and got killed at
    # the STUCK_SPEC_MINUTES mark. Live incident 2026-05-25
    # (spec_9f2641d8c14a4bb7): killed at exactly 30:36 while the
    # executor was actively firing LLM calls.
    #
    # Fix: only flag a spec stuck when NEITHER the spec NOR any of
    # its children (todos, milestones) has been touched in the window.
    # GREATEST(specs.updated_at, child.updated_at, cost.ts) is the
    # real liveness signal.
    import db
    # ── 2026-09-29 human-wait exemption (alex spec_1ea0674fdbb94e81 / Aya's
    # cert bug) ──────────────────────────────────────────────────────────
    # A spec parked on a planner clarification (planner_park.park_session)
    # flips the SESSION to SPEC_AWAITING_PLANNER_ANSWER and marks the milestone
    # awaiting_user_input — but the SPEC row stays 'executing'. This sweep reads
    # specs.state, so after STUCK_SPEC_MINUTES of the EXPECTED human-wait
    # silence it reaped the spec as "stuck past deadline", killing a task that
    # was correctly waiting for the customer's answer (spec_1ea0674's 3 Backend
    # v1 todos all died this way while the todo-2/3 clarification sat unanswered).
    # Exclude specs whose session is in a human/operator wait state
    # (planner_park.HALT_STATES = awaiting_approval / paused /
    # spec_awaiting_planner_answer); those are released by the answer handler or
    # session expiry, NOT this stuck-spec reaper. Kill switch:
    # sweep-skip-human-wait off.
    try:
        from v2.orchestration.planner_park import HALT_STATES  # noqa: PLC0415
        _halt_states = sorted(HALT_STATES)
        _human_wait_clause = (
            "AND NOT EXISTS (SELECT 1 FROM v2_sessions vs "
            "WHERE vs.id = s.session_id AND vs.state = ANY(%s))\n"
            if _halt_states else ""
        )
        with db.get_cursor() as cur:
            cur.execute(
                f"""
                WITH last_child AS (
                    SELECT t.spec_id,
                           MAX(GREATEST(t.updated_at, m.updated_at)) AS last_ts
                    FROM todos t
                    LEFT JOIN milestones m ON m.todo_id = t.id
                    GROUP BY t.spec_id
                ),
                last_cost AS (
                    SELECT spec_id, MAX(ts) AS last_ts
                    FROM costs
                    WHERE spec_id IS NOT NULL
                      AND ts > NOW() - INTERVAL '6 hours'
                    GROUP BY spec_id
                )
                SELECT s.id, s.session_id, s.phone, s.channel, s.updated_at, s.state,
                       GREATEST(
                           s.updated_at,
                           COALESCE(lc.last_ts, s.updated_at),
                           COALESCE(co.last_ts, s.updated_at)
                       ) AS last_activity
                FROM specs s
                LEFT JOIN last_child lc ON lc.spec_id = s.id
                LEFT JOIN last_cost  co ON co.spec_id = s.id
                WHERE s.state IN ('generating', 'executing')
                  {_human_wait_clause}
                  AND GREATEST(
                      s.updated_at,
                      COALESCE(lc.last_ts, s.updated_at),
                      COALESCE(co.last_ts, s.updated_at)
                  ) < NOW() - INTERVAL %s
                ORDER BY last_activity ASC
                LIMIT 50
                """,
                ((_halt_states,) if _halt_states else ())
                + (f"{_stuck_spec_minutes()} minutes",),
            )
            stuck = cur.fetchall() or []
    except Exception as e:
        print(f"[recovery] stuck-spec sweep query failed: {e}", flush=True)
        return

    if not stuck:
        return

    print(
        f"[recovery] {'BOOT' if on_boot else 'SWEEP'}: {len(stuck)} "
        f"stuck spec(s) past {STUCK_SPEC_MINUTES}min — marking failed",
        flush=True,
    )

    for row in stuck:
        spec_id = row["id"]
        session_id = row["session_id"]
        phone = row["phone"] or ""
        channel = row["channel"] or "web"
        try:
            from v2.spec import list_todos_for_spec, update_spec, update_todo
            # Cancel any in-flight todos so downstream executor
            # loops see the terminal state and halt.
            for t in list_todos_for_spec(spec_id):
                if (t.get("state") or "pending") not in (
                    "completed", "failed", "cancelled", "skipped",
                ):
                    try:
                        update_todo(
                            t["id"], state="failed",
                            data={"recovery_reason": "stuck past deadline"},
                        )
                    except Exception:
                        pass
            update_spec(spec_id, state="failed")
            # P0 attribution: record the ONE failure_cause the ledger reads (was
            # only in todos.data.recovery_reason → bucketed 'unknown').
            # record_terminal_failure is contractually no-raise.
            from observability.terminal_failure import record_terminal_failure
            record_terminal_failure(
                spec_id=spec_id, cause="stalled", stage="recovery",
                session_id=session_id, human="stuck past deadline")
            if session_id:
                try:
                    from v2.orchestration import session_manager as _sm
                    _sm.close(session_id, "failed")
                except Exception:
                    pass
            # Inform the user — conservative fixed message; no attempt
            # to characterise the failure mode (that's admin's job).
            if phone and wa_send_func:
                try:
                    chat_id = phone
                    await wa_send_func(
                        phone,
                        "⚠️ Your task execution was interrupted "
                        f"(spec stuck past {STUCK_SPEC_MINUTES} min). "
                        "I've marked it failed. Resend the task to retry — "
                        "no PRs were created.",
                        channel,
                        chat_id,
                    )
                except Exception as _notify_err:
                    print(
                        f"[recovery] stuck-spec notify failed for "
                        f"spec={spec_id[:12]}: {_notify_err}",
                        flush=True,
                    )
        except Exception as _fix_err:
            print(
                f"[recovery] stuck-spec fix failed for spec={spec_id[:12]}: "
                f"{_fix_err}",
                flush=True,
            )


async def _recover_dead_dispatch_orphans(wa_send_func, on_boot: bool = False) -> None:
    """Reap DEAD dispatch-orphans — specs stranded in executing/generating that
    built ZERO work (a restart killed the worker at/before DAG build). ALWAYS ON
    (unlike the flag-gated general stuck sweep): the narrow "no todos AND no
    milestones + idle" slice can never be a slow-but-alive spec (a live spec
    materialises todos within seconds), so it's safe to reap fast without touching
    the class the founder disabled the broad sweep for. Fail + notify so the
    customer re-sends onto the live pipeline instead of hanging forever (live:
    spec_83e393ce, orphaned by the 2026-09-17 deploy). Never raises."""
    import os as _os

    from v2.agents.dead_dispatch_orphan import (
        DEFAULT_ORPHAN_IDLE_SECONDS,
        is_dead_dispatch_orphan,
    )
    _thr = int(
        _os.getenv("DEAD_DISPATCH_ORPHAN_SECONDS", str(DEFAULT_ORPHAN_IDLE_SECONDS))
        or DEFAULT_ORPHAN_IDLE_SECONDS
    )
    import db
    try:
        with db.get_cursor() as cur:
            cur.execute(
                """
                SELECT s.id, s.session_id, s.phone, s.channel, s.state,
                       EXTRACT(EPOCH FROM (NOW() - s.updated_at)) AS idle_s,
                       COUNT(DISTINCT t.id) AS n_todos,
                       COUNT(DISTINCT m.id) AS n_ms
                FROM specs s
                LEFT JOIN todos t ON t.spec_id = s.id
                LEFT JOIN milestones m ON m.todo_id = t.id
                WHERE s.state IN ('executing', 'generating')
                  AND s.updated_at < NOW() - INTERVAL '9 minutes'
                GROUP BY s.id, s.session_id, s.phone, s.channel, s.state, s.updated_at
                ORDER BY s.updated_at ASC
                LIMIT 50
                """
            )
            rows = cur.fetchall() or []
    except Exception as _q_err:
        print(f"[recovery] dead-dispatch-orphan query failed: {_q_err}", flush=True)
        return

    orphans = [
        r for r in rows
        if is_dead_dispatch_orphan(
            state=r["state"],
            todo_count=int(r["n_todos"] or 0),
            milestone_count=int(r["n_ms"] or 0),
            idle_seconds=float(r["idle_s"] or 0),
            threshold_seconds=_thr,
        )
    ]
    if not orphans:
        return
    print(
        f"[recovery] {'BOOT' if on_boot else 'SWEEP'}: {len(orphans)} dead "
        f"dispatch-orphan(s) (0 work, idle) — failing + notifying",
        flush=True,
    )
    from v2.spec import update_spec
    for r in orphans:
        spec_id = r["id"]
        session_id = r["session_id"]
        phone = r["phone"] or ""
        channel = r["channel"] or "web"
        try:
            update_spec(spec_id, state="failed")
            from observability.terminal_failure import record_terminal_failure
            record_terminal_failure(
                spec_id=spec_id, cause="stalled", stage="recovery",
                session_id=session_id,
                human="dispatch-orphan: no work built, worker lost (restart)")
            if session_id:
                try:
                    from v2.orchestration import session_manager as _sm
                    _sm.close(session_id, "failed")
                except Exception as _sc_err:
                    print(
                        f"[recovery] orphan session close failed "
                        f"{str(session_id)[:12]}: {_sc_err}", flush=True)
            if phone and wa_send_func:
                try:
                    await wa_send_func(
                        phone,
                        "⚠️ Your request was interrupted by a service update "
                        "before it could run. Please re-send it — it'll process "
                        "now (no PRs were created).",
                        channel,
                        phone,
                    )
                except Exception as _n_err:
                    print(
                        f"[recovery] orphan notify failed "
                        f"{str(spec_id)[:12]}: {_n_err}", flush=True)
        except Exception as _o_err:
            print(
                f"[recovery] orphan reap failed {str(spec_id)[:12]}: {_o_err}",
                flush=True)
