"""v2/orchestration/resumer.py — picks up /retry-flipped milestones.

Runs as an ARQ cron job (see job_queue/worker.py). Every minute:

  1. Scan milestones for the retry marker
        status = 'pending'
        AND data.retry_requested = 'true'
        AND parent spec is non-terminal
        AND updated_at > 15s ago  (debounce: skip ones the live
                                    pipeline is mid-flight on)
  2. Per-spec advisory lock — `pg_try_advisory_lock(hash(spec_id))`
     so two workers running the cron concurrently don't both
     re-dispatch the same milestone.
  3. Clear the marker BEFORE dispatching, so a crash inside the
     dispatch doesn't leave the row spinning forever.
  4. Call spec_pipeline.resume_milestone(milestone_id) — the public
     bridge into _execute_milestone.

Why DB-side scanning rather than an in-process queue
----------------------------------------------------
Multi-instance deploys + worker restarts. The retry marker has to
survive a worker crash; a Redis queue would lose pending retries on
flush. The DB row already encodes the state machine — we just read it.

Hard rules
----------
* Resumer is BEST-EFFORT. A failure to dispatch one milestone never
  affects the others in the same tick.
* No retries beyond the natural one. If the dispatch itself fails
  (e.g. session vanished), the milestone goes to status='failed' via
  the normal pipeline error path; user can /retry again.
* Tick-level fairness: cap per-tick to LIMIT rows so one big spec
  can't starve others.
"""
from __future__ import annotations

import asyncio
import json
import logging

import db

from . import transitions as _tr

_log = logging.getLogger("squadcode.resumer")


# Cap milestones dispatched per tick so a backlog of N retries doesn't
# fan out to N parallel _execute_milestone calls (each spawns a Claude
# session). Bedrock TPM is the practical ceiling.
_TICK_LIMIT = 5

# Debounce — a milestone whose updated_at is fresher than this is
# probably mid-flight in the live pipeline; skip it.
_DEBOUNCE_SECONDS = 15

# Spec states the resumer treats as "do nothing here" — the user has
# already torched the spec, no point reviving it.
_SPEC_DEAD = ("cancelled", "expired", "rejected")


async def resume_pending_retries() -> dict:
    """One scan + dispatch pass. Returns a small dict of stats for
    cron-level observability."""
    candidates = _scan_candidates()
    if not candidates:
        retry_stats = {"scanned": 0, "dispatched": 0,
                       "skipped_locked": 0, "errors": 0}
    else:
        # 2026-09-30 (OOM-wedge fix): each _dispatch_one calls
        # resume_milestone → a full _execute_milestone (Claude session +
        # repo clone + build) — a HEAVY branch. This gather had NO
        # concurrency bound at all; _TICK_LIMIT only caps rows-per-tick,
        # not how many run at once, and back-to-back ticks could stack
        # heavy resumes on a tight box. Route every branch through the
        # memory-aware governor so concurrency drops (or serializes)
        # when RAM is low, then fails open on a bounded timeout. Fully
        # fail-safe: any governor error behaves exactly like the old
        # plain gather.
        from v2.parallel_governor import MemoryGovernor  # noqa: PLC0415

        _gov = MemoryGovernor(cap=len(candidates), name="resumer")

        async def _dispatch_governed(row: dict) -> str:
            async with _gov.admit():
                return await _dispatch_one(row)

        coros = [_dispatch_governed(row) for row in candidates]
        results = await asyncio.gather(*coros, return_exceptions=True)
        retry_stats = {"scanned": len(candidates), "dispatched": 0,
                       "skipped_locked": 0, "errors": 0}
        for r in results:
            if isinstance(r, Exception):
                retry_stats["errors"] += 1
                # ── 2026-05-18 (Phase G: G3) ──
                # Pre-fix: just incremented the counter and continued
                # — admin saw "errors: 1" with zero stack trace and
                # had to grep logs blindly. Log the exception type +
                # tail so debugging stranded specs is a fast triage.
                import traceback as _tb_rs
                _log.warning(
                    "[resumer] _dispatch_one raised %s: %s\n%s",
                    type(r).__name__, str(r)[:300],
                    "".join(_tb_rs.format_exception(type(r), r, r.__traceback__))[-800:],
                )
                continue
            if r == "dispatched":
                retry_stats["dispatched"] += 1
            elif r == "locked":
                retry_stats["skipped_locked"] += 1
            elif r == "error":
                retry_stats["errors"] += 1

    # Second sweep: arbitrary-stall recovery. Independent from /retry
    # — picks up milestones that died mid-flight when a worker
    # crashed. We mark them `failed` rather than auto-re-dispatching;
    # the user keeps control via /retry. This is what closes the
    # original "I have zero control of anything" complaint: a stalled
    # spec stops being invisible.
    stall_stats = _sweep_stalled_milestones()

    combined = {
        **{f"retry_{k}": v for k, v in retry_stats.items()},
        **{f"stall_{k}": v for k, v in stall_stats.items()},
    }
    if (retry_stats["dispatched"] or retry_stats["errors"]
            or stall_stats["marked_failed"] or stall_stats["errors"]):
        _log.info("resumer.tick", **combined)
    return combined


# ─────────────────────────────────────────────────────────────────────
# Scan
# ─────────────────────────────────────────────────────────────────────

def _scan_candidates() -> list[dict]:
    """Find pending milestones marked for retry. Returns at most
    _TICK_LIMIT rows. Ordered by retry_at so older retries go first."""
    try:
        rows = db.fetch_all(
            f"""
            SELECT m.id              AS milestone_id,
                   t.spec_id         AS spec_id,
                   m.ref_code        AS ref_code,
                   (m.data->>'retry_at') AS retry_at
              FROM milestones m
              JOIN todos t ON t.id = m.todo_id
              JOIN specs s ON s.id = t.spec_id
             WHERE m.status = 'pending'
               AND (m.data->>'retry_requested') = 'true'
               AND s.state NOT IN %s
               AND m.updated_at < NOW() - interval '{_DEBOUNCE_SECONDS} seconds'
             ORDER BY (m.data->>'retry_at') NULLS LAST, m.updated_at ASC
             LIMIT {_TICK_LIMIT}
            """,
            (_SPEC_DEAD,),
        )
        return [dict(r) for r in rows or []]
    except Exception as e:  # noqa: BLE001
        _log.warning("resumer.scan_failed", error=str(e)[:200])
        return []


# ─────────────────────────────────────────────────────────────────────
# Dispatch — one milestone, with locking
# ─────────────────────────────────────────────────────────────────────

async def _dispatch_one(row: dict) -> str:
    """Returns one of: 'dispatched' | 'locked' | 'error'."""
    milestone_id = row["milestone_id"]
    spec_id = row["spec_id"]

    if not _try_spec_lock(spec_id):
        return "locked"

    try:
        # Clear the marker BEFORE dispatching so a crash inside doesn't
        # loop. Resumer is at-most-once for the marker; the underlying
        # pipeline owns its own progress tracking.
        if not _clear_marker(milestone_id):
            return "error"

        try:
            _tr.record_event(
                entity_type="milestone", entity_id=milestone_id,
                event_type="milestone.resume_dispatch",
                actor="system",
                payload={"spec_id": spec_id, "ref_code": row.get("ref_code")},
            )
        except Exception:
            pass

        # Late import — avoids a startup-time circular through the
        # large spec_pipeline module (which imports siblings of this
        # file). Function-level import is cheap; resumer ticks are 60s.
        try:
            from .spec_pipeline import resume_milestone
        except Exception as e:  # noqa: BLE001
            _log.error("resumer.import_pipeline_failed", error=str(e)[:200])
            return "error"

        result = await resume_milestone(milestone_id)
        if not isinstance(result, dict) or not result.get("ok"):
            err = (result or {}).get("error") if isinstance(result, dict) else "unknown"
            _log.warning(
                "resumer.dispatch_returned_failure",
                ms=milestone_id[:24],
                error=str(err)[:200],
            )
            return "error"
        __import__("v2.orchestration.status_recompute", fromlist=["_"]).after_rerun(spec_id, result)  # rerun-recompute
        return "dispatched"
    finally:
        _release_spec_lock(spec_id)


# ─────────────────────────────────────────────────────────────────────
# Helpers — advisory lock, marker clear
# ─────────────────────────────────────────────────────────────────────

def _spec_lock_key(spec_id: str) -> int:
    """Stable 64-bit signed integer derived from spec_id for use with
    pg_try_advisory_lock(bigint)."""
    # md5 → 32 hex; take 15 → ≤ 60 bits → fits signed bigint range.
    # Lpad to keep it constant width so postgres doesn't sign-flip on
    # short inputs.
    return int(
        db.fetch_one(
            """
            SELECT ('x' || lpad(left(md5(%s), 15), 16, '0'))::bit(64)::bigint AS k
            """,
            (spec_id,),
        )["k"]
    )


def _try_spec_lock(spec_id: str) -> bool:
    try:
        row = db.fetch_one(
            "SELECT pg_try_advisory_lock(%s) AS got",
            (_spec_lock_key(spec_id),),
        )
        return bool(row and row.get("got"))
    except Exception as e:  # noqa: BLE001
        _log.warning("resumer.lock_acquire_failed",
                     spec=spec_id[:24], error=str(e)[:200])
        return False


def _release_spec_lock(spec_id: str) -> None:
    try:
        db.execute(
            "SELECT pg_advisory_unlock(%s)",
            (_spec_lock_key(spec_id),),
        )
    except Exception as e:  # noqa: BLE001
        _log.warning("resumer.lock_release_failed",
                     spec=spec_id[:24], error=str(e)[:200])


def _clear_marker(milestone_id: str) -> bool:
    """Strip retry_requested + retry_at from the milestone's data
    JSONB. If this fails, we don't dispatch (would loop)."""
    try:
        db.execute(
            """
            UPDATE milestones
               SET data = (COALESCE(data, '{}'::jsonb)
                           - 'retry_requested'
                           - 'retry_at'),
                   updated_at = NOW()
             WHERE id = %s
            """,
            (milestone_id,),
        )
        return True
    except Exception as e:  # noqa: BLE001
        _log.warning("resumer.clear_marker_failed",
                     ms=milestone_id[:24], error=str(e)[:200])
        return False


# ─────────────────────────────────────────────────────────────────────
# Arbitrary-stall recovery
# ─────────────────────────────────────────────────────────────────────
# What this catches that the /retry sweep doesn't:
#
#   Worker dies mid-_execute_milestone → milestone stuck `executing`
#                                         forever.
#   Worker dies mid-_plan_milestone     → milestone stuck `planning`
#                                         forever.
#   Worker dies before plan even starts → milestone stuck `intake` /
#                                         `pending`.
#
# Without this sweep the customer's /list shows the spec as "running"
# indefinitely with no recovery path. The sweep marks each stalled
# milestone `failed` — visible in /list, retryable via /retry — and
# rolls the parent spec to `partial_success` / `failed` if every
# milestone has reached a terminal state.
#
# 2026-09-12: auto-re-dispatch is now ON by default (the follow-up is wired).
# The event-loop-freeze fix (#487) makes freezes rare, but when one still slips
# through, killing recoverable work — a milestone that was mid-execution, or a
# sibling whose execution job was lost to the consumer restart — is the wrong
# call. We now RE-RUN it once (bounded, liveness-gated against double-billing via
# the costs table) instead of failing it.

import os as _os

_STALL_EXEC_MINUTES = int(_os.getenv("SQ_RESUMER_STALL_EXEC_MIN", "30"))
_STALL_PRE_EXEC_MINUTES = int(_os.getenv("SQ_RESUMER_STALL_PRE_MIN", "20"))
_STALL_TICK_LIMIT = int(_os.getenv("SQ_RESUMER_STALL_TICK_LIMIT", "10"))

# 2026-09-10: a CPU spike / event-loop starve freezes the executing milestone's
# heartbeat → the spec hangs, and pre-fix the sweep marked it `failed` (work
# lost). When ON, a transiently-wedged EXECUTING stall — or a never-claimed
# PRE-EXEC orphan (sibling whose execution job the restart dropped) — is instead
# RESET to 'pending' + marked retry_requested so the retry-dispatch loop re-runs
# it, BOUNDED to _AUTO_RESUME_MAX (default 1) so a genuinely-broken milestone
# still fails and never spins. Default ON (2026-09-12; follow-up now wired).
_AUTO_RESUME_STALLS = True
_AUTO_RESUME_MAX = 1

# 2026-09-11 (spec_98b4aee9 / spec_20802c8a): the heartbeat is an ASYNC task on
# the execution loop; a long/blocking provider call (kimi-k3) starves it, so
# heartbeat_at freezes while the executor is STILL making model calls. The sweep
# then killed a LIVE, progressing run — spec_20802c8a's executor emitted a call
# at 21:58 (21 min AFTER its last heartbeat) yet was marked failed. The COSTS
# table is a liveness signal INDEPENDENT of the starve-able heartbeat: if the
# executor billed a model call within this window, the milestone is alive and
# must NOT be swept. Tight (< the 30-min stall window) to bound any grace on a
# run that later truly hangs.
_EXECUTOR_ALIVE_MINUTES = int(_os.getenv("SQ_RESUMER_EXECUTOR_ALIVE_MIN", "10"))
# Hard ceiling for a LOCK-HELD-but-DEAD spec. A live pipeline holds the per-spec
# advisory lock (in-progress writes) and is normally skipped — but a HUNG task
# (spec_b2c7cb: its workspace was cleaned out mid contract-redo) holds the SESSION
# lock indefinitely, so the plain skip immortalised a dead spec as 'executing' (3h
# silent zombie, ZERO recovery events). Only break the lock when the run is
# PROVABLY dead: no billed model call within _EXECUTOR_ALIVE_MINUTES AND frozen
# past this ceiling (well beyond normal execution). Live specs bill costs → their
# lock is respected.
_LOCK_HELD_DEAD_CEILING_MIN = int(_os.getenv("SQ_RESUMER_LOCK_HELD_CEILING_MIN", "60"))

# Statuses we consider "in-flight" (not terminal). Mid-pipeline.
_IN_FLIGHT_STATUSES = ("intake", "pending", "planning", "executing")
# Spec states the resumer treats as recoverable — anything else means
# user already torched it or it ran to a clean finish.
_SPEC_RECOVERABLE = ("executing", "approved", "pending_approval")


def _should_break_stale_lock(status: str, executor_alive: bool,
                             frozen_min: float, ceiling_min: int) -> bool:
    """Whether a LOCK-HELD in-flight milestone is a provably-dead zombie safe to
    force-recover (the advisory-lock holder hung and will never release). True
    ONLY for an in-flight row (executing/planning/pending/intake) that is NOT alive
    (no recent billed call) AND frozen past the hard ceiling — so a live/slow run
    (billing costs, bumping its heartbeat) is never touched.

    2026-09-13: covers PLANNING too, not just executing — spec_e1b0814a (the 4th
    resubmit of the sync request) hung with its milestones frozen in `planning`
    behind the held lock; an executing-only break would have left it a zombie. The
    lock is per-SPEC and held by the one hung task, so any of its in-flight rows
    frozen past the ceiling proves the holder is dead. Pure."""
    import numbers  # noqa: PLC0415
    if status not in ("executing", "planning", "pending", "intake") or executor_alive:
        return False
    # frozen_min is a Python float (SQL ::float8); accept any numeric (incl.
    # Decimal) defensively. A None/non-numeric means we can't judge staleness →
    # do NOT break the lock (fail-safe skip).
    if not isinstance(frozen_min, numbers.Number) or isinstance(frozen_min, bool):
        return False
    return float(frozen_min) >= ceiling_min


def _sweep_stalled_milestones() -> dict:
    """Find + mark milestones that haven't heartbeated past the stall
    threshold. (No cause inference — we only know the heartbeat has
    gone silent; we don't know why.)

    Different staleness thresholds by status so we don't prematurely
    fail a milestone that's just slow:
      * executing  → 30 min (LLM+build can legitimately run 15-25 min)
      * planning   → 20 min (planner LLM tops out around 8 min)
      * intake/pending → 20 min (no excuse to sit there)

    2026-05-07 fix — distinguish "actively working but slow" from
    "queued, never started":
    The serial-analyses pipeline (per `feedback_serial_analyses.md`)
    means M2..M6 sit in `status=planning` waiting their turn while M1
    runs. The previous sweep killed them at 20 min idle — but they
    were never ACTIVELY planning, just queued. Customer-visible:
    spec S-WYB7K5 (Studyportal redesign, 2026-05-07 11:52 UTC) lost
    5 of 6 todos to this false-positive "likely worker crash" cascade.

    A planning/intake/pending milestone is only marked stalled when
    work has demonstrably STARTED on it: analysis OR plan field is
    non-empty. Empty-on-both means the orchestrator never reached it
    yet — kill is wrong, sweep skips it.

    Override path: set `data.crash_detected=true` on the row to force
    the sweep to mark it failed even when work hasn't started (used
    by explicit operator action).
    """
    try:
        rows = db.fetch_all(
            f"""
            SELECT m.id           AS milestone_id,
                   m.status       AS status,
                   m.ref_code     AS ref_code,
                   t.spec_id      AS spec_id,
                   m.updated_at   AS updated_at,
                   m.heartbeat_at AS heartbeat_at,
                   m.claimed_at   AS claimed_at,
                   m.todo_id      AS todo_id,
                   -- ::float8 so psycopg hands Python a float, NOT a Decimal
                   -- (Decimal is not numbers.Real → the ceiling check would
                   -- silently never fire; fable caught this as a prod no-op).
                   (EXTRACT(EPOCH FROM (NOW() - COALESCE(m.heartbeat_at, m.updated_at)))/60.0)::float8
                                  AS frozen_min
              FROM milestones m
              JOIN todos t ON t.id = m.todo_id
              JOIN specs s ON s.id = t.spec_id
             WHERE s.state IN %s
               AND (
                    -- 2026-05-23 fix (Acme S-7M6XVD incident):
                    -- pre-fix swept on m.updated_at, which is bumped by
                    -- ANY row mutation (claim, status change, data
                    -- patch). The serial-analyses pipeline claims all
                    -- milestones up front, so every claimed-but-queued
                    -- row had a fresh updated_at but its heartbeat_at
                    -- was frozen — and yet 30 min later the sweep still
                    -- killed each one. Six "no heartbeat in `executing`
                    -- for >30 min" sweep messages fired on one spec.
                    --
                    -- heartbeat_at is the ONLY field the heartbeat
                    -- loop bumps, and it only bumps the actively-worked
                    -- milestone. A frozen heartbeat_at past the
                    -- threshold = truly stranded. NULL heartbeat_at
                    -- means the milestone was claimed but the
                    -- heartbeat task never ran one tick on it; treat
                    -- as not-started and fall back to updated_at so
                    -- pre-claim rows still get caught by the legacy
                    -- behaviour.
                    (m.status = 'executing'
                     AND COALESCE(m.heartbeat_at, m.updated_at)
                         < NOW() - interval '{_STALL_EXEC_MINUTES} minutes')
                 OR (m.status IN ('planning','pending','intake')
                     AND m.updated_at < NOW() - interval '{_STALL_PRE_EXEC_MINUTES} minutes'
                     AND COALESCE(m.data->>'retry_requested', '') <> 'true'
                     -- 2026-09-09: NEVER sweep a spec that is legitimately
                     -- PARKED awaiting the customer's answer. planner_park
                     -- stamps data.awaiting_user_input=true (WHERE status=
                     -- 'planning'), releases the claim and nulls heartbeat_at
                     -- — so a WAITING spec looked exactly like a dead planner
                     -- and got failed as heartbeat_stall (spec_98b4aee9). The
                     -- 6h SPEC_AWAITING_PLANNER_ANSWER timeout owns that UX.
                     -- (Only branch 2: the marker is cleared to false BEFORE
                     -- kickoff, so a true marker on an 'executing' row is stale
                     -- and must NOT immortalise a genuinely-dead executor.)
                     AND COALESCE(m.data->>'awaiting_user_input', '') <> 'true'
                     -- Only fail when work has actually STARTED on this
                     -- milestone. analysis/plan filled = the analyzer or
                     -- planner touched it; bare empty rows are queued,
                     -- not stalled. Operator can override with
                     -- data.crash_detected=true.
                     AND (
                          COALESCE(LENGTH(m.analysis), 0) > 0
                       OR COALESCE(LENGTH(m.plan), 0) > 0
                       OR COALESCE(m.data->>'crash_detected', '') = 'true'
                     ))
               )
             ORDER BY COALESCE(m.heartbeat_at, m.updated_at) ASC
             LIMIT {_STALL_TICK_LIMIT}
            """,
            (_SPEC_RECOVERABLE,),
        )
    except Exception as e:  # noqa: BLE001
        _log.warning("resumer.stall_scan_failed", error=str(e)[:200])
        return {"scanned": 0, "marked_failed": 0, "errors": 1}

    if not rows:
        return {"scanned": 0, "marked_failed": 0, "errors": 0}

    stats = {"scanned": len(rows), "marked_failed": 0, "errors": 0, "auto_resumed": 0}
    for row in rows:
        if not _try_spec_lock(row["spec_id"]):
            # Normally a LIVE pipeline holds the lock (in-progress write) → skip.
            # BUT a HUNG task holds the session advisory lock forever (spec_b2c7cb:
            # workspace cleaned out mid contract-redo → task hung → 3h silent
            # zombie, never recovered because this skip fired every tick BEFORE the
            # liveness gate below could run). Break the lock ONLY when the run is
            # PROVABLY dead (no billed call in the alive window + frozen past the
            # hard ceiling) and fail it honestly (never re-dispatch — the holder may
            # still be hung). A live/slow spec bills costs → lock respected, skipped.
            if _should_break_stale_lock(
                    row["status"],
                    _executor_alive_within(row.get("todo_id"), _EXECUTOR_ALIVE_MINUTES),
                    row.get("frozen_min"), _LOCK_HELD_DEAD_CEILING_MIN):
                err = (f"lock-held zombie: pipeline task hung while holding the spec "
                       f"advisory lock — no billed model call in {_EXECUTOR_ALIVE_MINUTES} "
                       f"min and heartbeat frozen {_LOCK_HELD_DEAD_CEILING_MIN}+ min")
                if _mark_failed(row["milestone_id"], err):
                    stats["marked_failed"] += 1
                    stats["lock_held_zombie_recovered"] = (
                        stats.get("lock_held_zombie_recovered", 0) + 1)
                    try:
                        _tr.record_event(
                            entity_type="milestone", entity_id=row["milestone_id"],
                            event_type="milestone.stall_lock_held_zombie_failed",
                            actor="system",
                            payload={"from_status": row["status"],
                                     "ref_code": row.get("ref_code"),
                                     "frozen_min": round(float(row.get("frozen_min") or 0), 1)})
                    except Exception as _le:  # noqa: BLE001
                        _log.debug("resumer.lock_zombie_event_failed", error=str(_le)[:120])
            continue
        try:
            # LIVENESS GATE (2026-09-11): before touching an executing row, check
            # the costs table — if the executor billed a model call in the last
            # few minutes, the run is ALIVE (its async heartbeat was just starved
            # by a blocking provider call). Do NOT fail it and do NOT re-dispatch
            # it (that would double-run live work); refresh the heartbeat so it
            # keeps going and drops out of the next tick's stall query.
            if (row["status"] == "executing"
                    and _executor_alive_within(
                        row.get("todo_id"), _EXECUTOR_ALIVE_MINUTES)):
                _refresh_heartbeat(row["milestone_id"])
                stats["executor_alive"] = stats.get("executor_alive", 0) + 1
                try:
                    _tr.record_event(
                        entity_type="milestone",
                        entity_id=row["milestone_id"],
                        event_type="milestone.stall_skipped_executor_alive",
                        actor="system",
                        payload={"from_status": row["status"],
                                 "ref_code": row.get("ref_code"),
                                 "alive_within_min": _EXECUTOR_ALIVE_MINUTES},
                    )
                except Exception as _ae:
                    _log.debug("resumer.alive_event_failed", error=str(_ae)[:120])
                continue
            # Transiently-wedged EXECUTING stall (CPU spike / event-loop starve
            # froze the heartbeat): recover the work by re-dispatching once
            # instead of failing it. Flag-gated + bounded. Pre-exec stalls
            # (planning/pending/intake) still fail — they never really started.
            if (_AUTO_RESUME_STALLS and row["status"] == "executing"
                    and _auto_resume_stalled(row["milestone_id"], "executing")):
                stats["auto_resumed"] += 1
                try:
                    _tr.record_event(
                        entity_type="milestone",
                        entity_id=row["milestone_id"],
                        event_type="milestone.stall_auto_resumed",
                        actor="system",
                        payload={"from_status": row["status"],
                                 "ref_code": row.get("ref_code")},
                    )
                except Exception as _re:
                    _log.debug("resumer.auto_resume_event_failed", error=str(_re)[:120])
                continue
            # SIBLING-ORPHAN (2026-09-12): a pre-exec milestone that was planned
            # but NEVER claimed (claimed_at IS NULL) didn't stall — its execution
            # job was lost (e.g. the consumer restart that recovered a frozen
            # peer). Killing unrun work is wrong; RE-DISPATCH it once (bounded)
            # so it actually runs. Genuinely-queued rows are claimed up front, so
            # claimed_at IS NULL past the pre-exec window is a dropped job.
            if (_AUTO_RESUME_STALLS and row["status"] in ("planning", "pending")
                    and row.get("claimed_at") is None
                    and _auto_resume_stalled(row["milestone_id"], row["status"])):
                stats["auto_resumed"] += 1
                try:
                    _tr.record_event(
                        entity_type="milestone",
                        entity_id=row["milestone_id"],
                        event_type="milestone.stall_orphan_redispatched",
                        actor="system",
                        payload={"from_status": row["status"],
                                 "ref_code": row.get("ref_code")},
                    )
                except Exception as _oe:
                    _log.debug("resumer.orphan_redispatch_event_failed", error=str(_oe)[:120])
                continue
            err = _stall_message(row["status"], row.get("updated_at"))
            updated = _mark_failed(row["milestone_id"], err)
            if updated:
                stats["marked_failed"] += 1
                try:
                    _tr.record_event(
                        entity_type="milestone",
                        entity_id=row["milestone_id"],
                        event_type="milestone.stall_failed",
                        actor="system",
                        payload={
                            "from_status": row["status"],
                            "ref_code": row.get("ref_code"),
                            "minutes_stalled": _stall_minutes(
                                row["status"]
                            ),
                        },
                    )
                except Exception:
                    pass
            else:
                stats["errors"] += 1
        finally:
            _release_spec_lock(row["spec_id"])

    # Roll any spec whose milestones are all terminal to a terminal state —
    # EVERY tick, not only when the sweep just failed something. 2026-09-10
    # (spec_a2dbfe1c): a spec's milestones reached terminal status via NORMAL
    # execution (1 complete + 1 self-failed needing user input), so there was
    # no stalled milestone for the sweep to catch — marked_failed stayed 0 and
    # the spec hung in 'executing' for 3h+. The rollup query is staleness-
    # guarded (spec updated_at older than the exec threshold) so it can never
    # finalize a spec that is still actively dispatching milestones.
    _roll_up_specs_after_stall()

    return stats


def _stall_message(status: str, updated_at) -> str:
    """Concrete description of WHAT the sweep observed — no guesswork
    about the cause. The founder has explicitly banned `likely worker
    crash` and other hedging language in error messages; see
    `feedback_no_hedging_in_errors`. The sweep only knows the
    milestone hasn't heartbeated; it does NOT know why."""
    mins = _stall_minutes(status)
    return (
        f"no heartbeat in `{status}` for >{mins} min — "
        f"sweep marked failed"
    )


def _stall_minutes(status: str) -> int:
    return _STALL_EXEC_MINUTES if status == "executing" else _STALL_PRE_EXEC_MINUTES


def _last_executor_signal(milestone_id: str) -> dict:
    """Pull the most recent cost row(s) for this milestone so the sweep
    has something more useful than "no heartbeat" to persist into
    `data.last_executor_signal`.

    Without this, every sweep-killed milestone shows up in the admin
    panel with `data.last_error = "no heartbeat in <status> for >N min
    — sweep marked failed"` and zero clue WHAT the engine was doing
    when it went silent. With this, ops triage can see:
      - last_stage   = "planning" / "execution" / "analysis_synthesis"
      - last_model   = "openai/deepseek-v4-pro"
      - last_ts      = "2026-06-09T07:35:42Z"
      - last_out     = 0  (suggests model never produced)
      - calls_30min  = 12 (suggests tool loop, not provider hang)

    Pure read — never raises. Returns {} on any failure so the sweep
    can still mark the row failed even if the lookup blew up.

    Cost SELECT is bounded: last 60 minutes, max 20 rows.
    """
    try:
        rows = db.fetch_all(
            """
            SELECT model, stage, ts, output_tokens
              FROM costs
             WHERE metadata->>'milestone_id' = %s
                OR project_id IN (
                    SELECT project_id FROM milestones WHERE id = %s
                )
               AND ts > NOW() - interval '60 minutes'
             ORDER BY ts DESC
             LIMIT 20
            """,
            (milestone_id, milestone_id),
        )
    except Exception:
        return {}
    if not rows:
        return {}
    last = rows[0]
    return {
        "last_stage": last.get("stage") or "",
        "last_model": last.get("model") or "",
        "last_ts": str(last.get("ts") or ""),
        "last_output_tokens": int(last.get("output_tokens") or 0),
        "calls_60min": len(rows),
    }


def _executor_alive_within(todo_id: str, minutes: int) -> bool:
    """True when the executor BILLED a model call for THIS todo within the last
    `minutes` — proof the run is alive even though its async heartbeat was starved
    by a blocking provider call.

    2026-09-13 (fable): keyed on `costs.todo_id` (a real, populated column) — the
    prior `metadata->>'milestone_id'` filter matched NOTHING (no code ever wrote
    that key), so this liveness gate was a silent no-op in prod for BOTH the
    lock-held-zombie check and the 2026-09-11 main-path starve guard. todo_id is
    the finest grain costs actually carry; a sibling milestone under the same todo
    can read as alive → we skip (never fail) it, the SAFE bias for a kill-guard.
    Pure read; on any error returns False (fail-safe, never immortalises a row)."""
    if not todo_id:
        return False
    try:
        rows = db.fetch_all(
            """
            SELECT 1
              FROM costs
             WHERE todo_id = %s
               AND ts > NOW() - make_interval(mins => %s)
             LIMIT 1
            """,
            (todo_id, int(minutes)),
        )
        return bool(rows)
    except Exception as e:  # noqa: BLE001
        _log.debug("resumer.alive_check_failed", todo=str(todo_id)[:24], error=str(e)[:160])
        return False


def _refresh_heartbeat(milestone_id: str) -> None:
    """Stamp heartbeat_at=NOW() on a still-executing milestone whose heartbeat was
    starved, so this tick's sweep leaves it alone AND it drops out of the next
    tick's stall query. Best-effort; never raises."""
    try:
        db.execute(
            "UPDATE milestones SET heartbeat_at = NOW(), updated_at = NOW() "
            "WHERE id = %s AND status = 'executing'",
            (milestone_id,),
        )
    except Exception as e:  # noqa: BLE001
        _log.warning("resumer.hb_refresh_failed", ms=milestone_id[:24], error=str(e)[:160])


def _auto_resume_stalled(milestone_id: str, from_status: str = "executing") -> bool:
    """Reset a RECOVERABLE milestone back to 'pending' AND mark it for retry ONCE
    so the retry-dispatch loop actually RE-RUNS it, instead of failing it.

    Critical: setting status='pending' ALONE is a no-op — `_scan_candidates`
    dispatches only rows with `data.retry_requested='true'`, so before this fix a
    reset milestone just sat pending and got re-swept to `failed` 20-30 min later
    (the backstop was dead). We now stamp `retry_requested`/`retry_at` too, which
    is what wires the follow-up the original comment deferred.

    Bounded by data.auto_resume_count < _AUTO_RESUME_MAX so a genuinely-broken
    milestone still fails — no spin loop. Clears the claim + heartbeat so dispatch
    re-claims cleanly (mirrors planner_park's release). ``from_status`` scopes the
    guarded UPDATE: an EXECUTING stall (heartbeat froze mid-run) or a never-claimed
    PRE-EXEC orphan (its execution job was lost to a consumer restart). Returns True
    if reset (caller then skips mark-failed)."""
    try:
        rows = db.fetch_all(
            "SELECT COALESCE((data->>'auto_resume_count')::int, 0) AS n "
            "FROM milestones WHERE id = %s",
            (milestone_id,),
        )
        n = int((rows[0]["n"] if rows else 0) or 0)
        if n >= _AUTO_RESUME_MAX:
            return False
        db.execute(
            "UPDATE milestones "
            "SET status = 'pending', claimed_by = NULL, heartbeat_at = NULL, "
            "    claim_fingerprint = NULL, updated_at = NOW(), "
            "    data = COALESCE(data, '{}'::jsonb) || %s::jsonb "
            "WHERE id = %s AND status = %s",
            (json.dumps({"auto_resume_count": n + 1,
                         "retry_requested": "true"}),
             milestone_id, from_status),
        )
        _log.info("resumer.auto_resumed_stall", ms=milestone_id[:24],
                  attempt=n + 1, from_status=from_status)
        return True
    except Exception as e:  # noqa: BLE001
        _log.warning("resumer.auto_resume_failed", ms=milestone_id[:24], error=str(e)[:200])
        return False


def _mark_failed(milestone_id: str, error: str) -> bool:
    """Flip a milestone to status='failed' with the stall reason.
    Goes through v2.spec.update_milestone_status so the audit log
    fires (transitions.audit_update_state catches the change).

    2026-06-09 — before flipping, snapshot the last executor signal
    (last cost row's model + stage + ts + output_tokens + call count)
    into `data.last_executor_signal`. This survives the sweep so ops
    triage can see what the engine was doing when it went silent.
    Pure best-effort: signal lookup failures don't block the mark-fail.
    """
    try:
        # Late import — same circular-avoidance pattern as the /retry
        # dispatch path. spec_pipeline imports siblings of this file.
        from v2 import spec as _v2_spec
        # Snapshot the engine's last activity BEFORE marking failed.
        # The signal row goes into data alongside last_error.
        _signal = _last_executor_signal(milestone_id)
        if _signal:
            try:
                db.execute(
                    "UPDATE milestones "
                    "SET data = COALESCE(data, '{}'::jsonb) || %s::jsonb "
                    "WHERE id = %s",
                    (json.dumps({"last_executor_signal": _signal}), milestone_id),
                )
            except Exception as _sig_err:
                _log.warning(
                    "resumer.signal_persist_failed",
                    ms=milestone_id[:24], error=str(_sig_err)[:200],
                )
        row = _v2_spec.update_milestone_status(
            milestone_id, status="failed", error=error,
        )
        return bool(row)
    except Exception as e:  # noqa: BLE001
        _log.warning("resumer.mark_failed_error",
                     ms=milestone_id[:24], error=str(e)[:200])
        return False


def _roll_up_specs_after_stall() -> None:
    """For every spec where the stall sweep just terminated milestones,
    check if the whole spec is now done — if every milestone is in a
    terminal status, flip the spec to its rollup state.

    Cheap because we only look at specs that have at least one
    milestone in a terminal status freshly written; bounded by the
    same limit as the sweep itself."""
    try:
        rows = db.fetch_all(
            f"""
            SELECT s.id AS spec_id,
                   COUNT(*)                                     AS total,
                   COUNT(*) FILTER (WHERE m.status = 'failed')  AS failed,
                   COUNT(*) FILTER (WHERE m.status IN
                       ('completed','complete','cancelled','skipped'))   AS clean_terminal,
                   COUNT(*) FILTER (WHERE m.status NOT IN
                       ('completed','complete','failed','cancelled','skipped')) AS in_flight
              FROM specs s
              JOIN todos t ON t.spec_id = s.id
              JOIN milestones m ON m.todo_id = t.id
             WHERE s.state IN %s
               -- Race guard: only reconcile specs that have gone QUIET. A spec
               -- still actively creating/dispatching milestones has a fresh
               -- updated_at; finalizing it between milestone creation would
               -- prematurely terminate live work. A truly-hung spec's
               -- updated_at is frozen well past the exec threshold.
               AND s.updated_at < NOW() - interval '{_STALL_EXEC_MINUTES} minutes'
             GROUP BY s.id
             HAVING COUNT(*) FILTER (WHERE m.status NOT IN
                       ('completed','complete','failed','cancelled','skipped')) = 0
             LIMIT {_STALL_TICK_LIMIT}
            """,
            (_SPEC_RECOVERABLE,),
        )
    except Exception as e:  # noqa: BLE001
        _log.warning("resumer.spec_rollup_scan_failed", error=str(e)[:200])
        return

    for r in rows or []:
        total = int(r["total"] or 0)
        failed = int(r["failed"] or 0)
        # Rollup rule:
        #   total>0 AND failed==total              → spec failed
        #   failed>0 AND failed<total              → partial_success
        #   failed==0                              → completed
        if failed == total:
            new_state = "failed"
        elif failed > 0:
            new_state = "partial_success"
        else:
            new_state = "completed"
        try:
            from v2 import spec as _v2_spec
            _v2_spec.update_spec(r["spec_id"], state=new_state)
        except Exception as e:  # noqa: BLE001
            _log.warning(
                "resumer.spec_rollup_update_failed",
                spec=str(r["spec_id"])[:24], error=str(e)[:200],
            )
