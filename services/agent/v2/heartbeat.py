"""v2/heartbeat.py — milestone-claim heartbeat for container-restart recovery.

Two responsibilities:

  1. CONTAINER_FINGERPRINT — a uuid4 generated once at container start.
     Every milestone the executor claims gets stamped with this value.
     A fresh container has a fresh fingerprint, so stranded claims
     (from a now-dead container) never match the live one.

  2. heartbeat task — a background coroutine that updates
     `milestones.heartbeat_at = NOW()` every HEARTBEAT_INTERVAL seconds
     for every milestone claim_fingerprint == CONTAINER_FINGERPRINT.
     Recovery considers a claim stranded when heartbeat_at < NOW() - 2min
     AND fingerprint mismatch — both required.

The heartbeat task is fire-and-forget at container start. If it dies,
the next scan window (~2min) will mark the owned milestones stranded
and the next container can recover them. So the worst-case is one
heartbeat-task-restart cycle of delay, not data loss.
"""
from __future__ import annotations

import asyncio
import logging
import os
import uuid

_log = logging.getLogger(__name__)


# ── Container identity ──────────────────────────────────────────────


def _resolve_fingerprint() -> str:
    """Stable per-container UUID. Set via env var if the operator wants
    a deterministic value (helpful for log correlation), else generate
    once at import. Cached on first read so it doesn't change across
    threads/coroutines within a container.
    """
    env = (os.getenv("SQ_CONTAINER_FINGERPRINT", "") or "").strip()
    if env:
        return env
    return f"ct_{uuid.uuid4().hex[:16]}"


CONTAINER_FINGERPRINT: str = _resolve_fingerprint()


def container_fingerprint() -> str:
    """Stable getter; lets test fixtures monkey-patch via a module-level
    rebind without callers caring how it was resolved."""
    return CONTAINER_FINGERPRINT


# ── Heartbeat task ──────────────────────────────────────────────────


HEARTBEAT_INTERVAL_S = int(os.getenv("SQ_MILESTONE_HEARTBEAT_S", "30") or 30)
# Recovery considers a claim stranded after STRANDED_AFTER_S of heartbeat
# silence. Must be >> HEARTBEAT_INTERVAL_S (3-4x) so a brief task hiccup
# doesn't false-positive into recovery.
# ── 2026-05-18 (Phase C: C4) ──
# Default raised 120s → 600s. Pre-fix threshold was tight enough that
# a single long Bedrock streaming call (Claude 4 with 50K-token context
# can stream for 7-9 minutes) could skew the heartbeat past it; the
# recovery sweep on a peer container then false-positively marked
# live milestones stranded and re-fired them, producing the two-
# containers-running-the-same-milestone race that 044 (claim_milestone)
# was added to defend against. Six-minute floor leaves comfortable
# headroom for legitimate long calls while still catching a truly dead
# worker within a reasonable window.
# Operators can still tune via SQ_MILESTONE_STRANDED_AFTER_S.
STRANDED_AFTER_S = int(os.getenv("SQ_MILESTONE_STRANDED_AFTER_S", "600") or 600)


# Set of LIVE finalize-lock fingerprints currently held by an in-process
# `_finalize_per_todo_pipeline_v2` coroutine. The heartbeat task uses
# this to bump ONLY active locks — a fingerprint left in the DB after
# the coroutine died won't be in this set, so its `finalize_started_at`
# ages past the 2h stale TTL and the next finalize call can claim it.
#
# Updated via `register_active_finalize_fp(fp)` on entry and
# `unregister_active_finalize_fp(fp)` on exit (try/finally in the
# finalize coroutine).
_ACTIVE_FINALIZE_FPS: set[str] = set()


def register_active_finalize_fp(fp: str) -> None:
    """Add `fp` to the set of finalize locks the heartbeat should bump.
    Called by `_finalize_per_todo_pipeline_v2` right after acquiring its
    DB lock. Idempotent."""
    if fp:
        _ACTIVE_FINALIZE_FPS.add(fp)


def unregister_active_finalize_fp(fp: str) -> None:
    """Remove `fp` from the set. Called by the finalize coroutine's
    finally block so heartbeats stop bumping the lock even if the
    coroutine raised. Idempotent."""
    _ACTIVE_FINALIZE_FPS.discard(fp)

# Session-level kickoff lock TTL. A live holder is kept fresh by the heartbeat
# loop below, which bumps kickoff_locked_at every HEARTBEAT_INTERVAL_S (30s) —
# and the executor's LLM call runs via asyncio.to_thread, so the event loop (and
# thus the heartbeat) keeps ticking even through a 3-min model call. So the TTL
# only needs to cover a few missed heartbeats, NOT the whole todo duration.
#
# 2026-06-22 incident (spec_623330115 / d5c1fcec): this was 1800s (30 min). When
# the lock holder died on a container restart mid-spec, its lock stayed "live"
# for the full 30 min — every chain-advance AND the recovery sweep got
# dup-suppressed by the orphaned lock → the spec stalled 28 min and was force-
# failed. 600s (= 20 missed 30s heartbeats) is the SAFETY FLOOR enforced by
# test_kickoff_stale_after_s_longer_than_heartbeat (TTL must be >= 20x the
# heartbeat interval): long enough that a live holder whose heartbeat is briefly
# delayed (event-loop starvation / GC / slow DB) can't have its lock stolen
# mid-execution — the 2026-05-17 SCORM dup-build class — yet short enough to
# self-heal an orphan in ~10 min instead of 30. (180s was tried first but
# undercut that floor → premature steals.) claim_milestone still guards against
# duplicate builds; the SIGTERM lock-release (main.py shutdown) makes a normal
# restart instant, so this TTL only backstops UNGRACEFUL death (OOM/SIGKILL).
# Override via env. Recovery's steal threshold reads the same env.
KICKOFF_STALE_AFTER_S = int(os.getenv("SQ_KICKOFF_STALE_AFTER_S", "600") or 600)


async def heartbeat_loop() -> None:
    """Background task: bump heartbeat_at on every milestone claimed
    by THIS container. Sleeps HEARTBEAT_INTERVAL_S between ticks.
    Runs forever; cancellation is the only way to stop it.

    A single UPDATE per tick covers all owned milestones — usually 1-3
    in flight on a single container, never an expensive query.
    """
    while True:
        try:
            await asyncio.sleep(HEARTBEAT_INTERVAL_S)
            _bump_heartbeats()
        except asyncio.CancelledError:
            _log.info("[heartbeat] task cancelled — exiting")
            raise
        except Exception as e:
            _log.warning("[heartbeat] tick failed: %s", e)
            # Don't break the loop — next tick will retry.


def _bump_heartbeats() -> None:
    """Synchronous DB write — fast, single UPDATE, no transaction
    contention beyond the milestones rows we own.

    Two writes per tick:
      1. milestones.heartbeat_at — anywhere this container's
         fingerprint claims an active row.
      2. v2_sessions.kickoff_locked_at — anywhere this container
         holds the session-level kickoff lock (047). Without this,
         long todos would lose their lock to the 30-min stale TTL
         and a second container could re-fire the same kickoff.
    """
    # Run the two UPDATEs in SEPARATE transactions so a failure on one
    # (e.g. v2_sessions.kickoff_lock not yet migrated on a fresh deploy)
    # doesn't roll back the other. Without this split, a pre-migration
    # container would silently lose ALL milestone heartbeats every tick
    # — recovery would then mark every in-flight milestone stranded
    # within STRANDED_AFTER_S.
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute(
                """
                UPDATE milestones
                   SET heartbeat_at = NOW()
                 WHERE claim_fingerprint = %s
                   AND status IN ('planning', 'executing')
                """,
                (CONTAINER_FINGERPRINT,),
            )
    except Exception as e:
        _log.warning("[heartbeat] milestones heartbeat failed: %s", e)
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute(
                """
                UPDATE v2_sessions
                   SET kickoff_locked_at = NOW()
                 WHERE kickoff_lock = %s
                """,
                (CONTAINER_FINGERPRINT,),
            )
    except Exception as e:
        _log.warning("[heartbeat] v2_sessions kickoff heartbeat failed: %s", e)
    # ── 2026-05-18 (Phase C: C3) — bump finalize locks ─────────────
    # `_finalize_per_todo_pipeline_v2` writes a fingerprint of the form
    # `fl_<CONTAINER_FINGERPRINT>_<uuid>` into data.finalize_in_progress
    # and `data.finalize_started_at` as the freshness timestamp. With
    # a 2-hour stale TTL legitimately-long multi-project finalizes
    # (10-project monorepos can run ~40min) keep their lock — but if
    # the finalize stretches past 2h we still need a heartbeat to
    # prevent a peer container's recovery sweep from stealing the lock
    # mid-flight. This UPDATE bumps `finalize_started_at` for every
    # session whose lock fingerprint is in the LIVE set
    # (`_ACTIVE_FINALIZE_FPS`). Pre-fix this bumped EVERY lock starting
    # with `fl_<this container's fp>_` — including locks left behind
    # by previous finalize coroutines that died. The dead lock then
    # never aged past the 2h stale TTL because the heartbeat kept
    # refreshing it, so subsequent finalize attempts on the same
    # session bailed forever. Tracking active fingerprints in a set
    # closes that window: when the finalize coroutine exits (success,
    # exception, or cancellation), it removes its fp from the set.
    active_fps = list(_ACTIVE_FINALIZE_FPS)
    if not active_fps:
        return
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute(
                """
                UPDATE v2_sessions
                   SET data = jsonb_set(
                       data, '{finalize_started_at}',
                       to_jsonb(NOW() AT TIME ZONE 'utc')::jsonb,
                       true
                   )
                 WHERE (data->>'finalize_in_progress') = ANY(%s)
                """,
                (active_fps,),
            )
    except Exception as e:
        _log.warning("[heartbeat] v2_sessions finalize-lock heartbeat failed: %s", e)


_HEARTBEAT_TASK: asyncio.Task | None = None


def start_heartbeat_task(loop: asyncio.AbstractEventLoop | None = None) -> asyncio.Task:
    """Schedule heartbeat_loop on the current event loop.

    ── 2026-05-18 (Phase G: G5) ──
    Pre-fix the docstring said "idempotent in practice because main.py
    calls this once" — but FastAPI deployed with N uvicorn workers
    fired startup once per worker, creating N heartbeat tasks per
    process. Each ticked every 30s + did two UPDATEs → N× DB load and
    lock contention with kickoff_lock. Now: module-level guard so
    repeated calls return the existing task instead of spawning more.
    """
    global _HEARTBEAT_TASK
    if _HEARTBEAT_TASK is not None and not _HEARTBEAT_TASK.done():
        _log.info("[heartbeat] task already running — reusing")
        return _HEARTBEAT_TASK
    loop = loop or asyncio.get_event_loop()
    _HEARTBEAT_TASK = loop.create_task(heartbeat_loop(), name="milestone_heartbeat")
    _log.info(
        "[heartbeat] task started: fingerprint=%s interval=%ds stranded_after=%ds",
        CONTAINER_FINGERPRINT, HEARTBEAT_INTERVAL_S, STRANDED_AFTER_S,
    )
    return _HEARTBEAT_TASK


# ── Claim helper ────────────────────────────────────────────────────


def try_acquire_session_kickoff(sid: str) -> bool:
    """Atomic session-level claim for `_kickoff_todo_v2` (047).

    Returns True if THIS call won the claim — caller MUST eventually
    release via `release_session_kickoff(sid)` from a `finally` block.

    Returns False if another container's fingerprint already holds a
    LIVE claim on this session. Caller should return silently — its
    work is a duplicate that the live holder is already doing.

    Atomicity comes from a single `UPDATE ... WHERE ... RETURNING`:
    the WHERE clause succeeds only if the lock is free OR stale (older
    than KICKOFF_STALE_AFTER_S). A row in RETURNING means we own it.

    The "OR kickoff_lock = our_fp" alternative is INTENTIONALLY OMITTED.
    If our own fp already holds the lock and the call is from another
    async task in the same container (e.g. recovery + normal advance
    both firing), the WHERE fails → we return False → the caller
    suppresses the duplicate. Legitimate same-async-stack re-entry
    (the recursive `_kickoff_todo_v2` calls at idx-advance boundaries)
    is handled by a ContextVar in the caller, not the DB.

    DB error → retry briefly, then FAIL-CLOSED. Pre-2026-05-18 behavior
    was fail-OPEN ("a stuck task is worse than a rare duplicate") — but
    under a real DB hiccup (RDS reader failover, connection pool
    exhaustion), MULTIPLE containers simultaneously hit the same
    exception and ALL fail-OPEN for the same session → duplicate
    execution. That's the 2026-05-17 SCORM-incident shape.
    Fail-closed under DB stress is correct: the next inbound message
    (or the next heartbeat tick) retries, and we never serve duplicate
    work as a side effect of an infra blip.
    """
    import time as _time
    last_err: Exception | None = None
    for attempt in range(3):
        try:
            import db
            with db.get_cursor() as cur:
                cur.execute(
                    """
                    UPDATE v2_sessions
                       SET kickoff_lock = %s,
                           kickoff_locked_at = NOW()
                     WHERE id = %s
                       AND (kickoff_lock IS NULL
                            OR kickoff_locked_at < NOW() - (INTERVAL '1 second' * %s))
                    RETURNING kickoff_lock
                    """,
                    (CONTAINER_FINGERPRINT, sid, KICKOFF_STALE_AFTER_S),
                )
                row = cur.fetchone()
                if row and (row.get("kickoff_lock") == CONTAINER_FINGERPRINT):
                    return True
                # UPDATE matched no row. Two possibilities:
                #   (a) The session doesn't exist at all (rare prod, common
                #       in tests with stub DBs) — fail-OPEN so the caller's
                #       own "missing v2 state" check handles it.
                #   (b) The session exists but the lock is held by another
                #       container's live fingerprint — genuine duplicate;
                #       return False so the caller suppresses.
                cur.execute(
                    "SELECT id, kickoff_lock FROM v2_sessions WHERE id = %s",
                    (sid,),
                )
                existing = cur.fetchone()
                if not existing:
                    return True  # case (a) — fail-OPEN
                return False  # case (b) — genuine duplicate
        except Exception as e:
            last_err = e
            if attempt < 2:
                _log.warning(
                    "[heartbeat] try_acquire_session_kickoff(%s) "
                    "attempt %d/3 failed: %s — retrying",
                    sid, attempt + 1, e,
                )
                _time.sleep(0.2 * (attempt + 1))  # 0.2s, 0.4s
                continue
    _log.error(
        "[heartbeat] try_acquire_session_kickoff(%s) exhausted 3 "
        "attempts: %s — failing CLOSED to avoid duplicate kickoff",
        sid, last_err,
    )
    return False


def release_session_kickoff(sid: str) -> None:
    """Release the session kickoff lock IFF this container holds it.

    The fingerprint guard makes this safe to call from any code path —
    if we never acquired (or another container stole the stale claim
    while we were running), the UPDATE matches no row and is a no-op.
    """
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute(
                """
                UPDATE v2_sessions
                   SET kickoff_lock = NULL,
                       kickoff_locked_at = NULL
                 WHERE id = %s
                   AND kickoff_lock = %s
                """,
                (sid, CONTAINER_FINGERPRINT),
            )
    except Exception as e:
        _log.warning(
            "[heartbeat] release_session_kickoff(%s) failed: %s",
            sid, e,
        )


def release_all_session_kickoffs() -> int:
    """Release EVERY kickoff_lock held by THIS container's fingerprint.

    Called from the graceful-shutdown hook (SIGTERM, e.g. an EB/Docker
    deploy). 2026-06-22: a container that died mid-spec left its
    kickoff_lock live for the whole KICKOFF_STALE_AFTER_S window, so
    every chain-advance + the recovery sweep were dup-suppressed until
    the TTL expired → a multi-minute stall on every deploy. Releasing
    our locks on the way out lets a peer container pick the chain up
    IMMEDIATELY instead of waiting for the lock to age out. Best-effort:
    a hard crash (SIGKILL/OOM) skips this and falls back to the (now
    short) TTL. Returns the number of locks released."""
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute(
                """
                UPDATE v2_sessions
                   SET kickoff_lock = NULL,
                       kickoff_locked_at = NULL
                 WHERE kickoff_lock = %s
                """,
                (CONTAINER_FINGERPRINT,),
            )
            n = cur.rowcount or 0
        if n:
            _log.info("[heartbeat] released %d kickoff lock(s) on shutdown", n)
        return n
    except Exception as e:
        _log.warning("[heartbeat] release_all_session_kickoffs failed: %s", e)
        return 0


def claim_milestone(milestone_id: str) -> bool:
    """Stamp this container's fingerprint + claimed_at + initial
    heartbeat_at onto the milestone. Called from the executor right
    before/after `update_milestone_status(status='executing')` so
    recovery can identify stranded claims.

    Returns True on success, False on DB error (logged) OR when
    another container holds a LIVE claim on this milestone.

    ── 2026-05-18 (Phase B: B8) ──
    Pre-fix this method ran an unguarded `UPDATE ... WHERE id=%s` —
    any caller (including the recovery agent re-firing a milestone
    that ANOTHER container was already executing) overwrote the live
    container's fingerprint. Once the live container's fingerprint was
    gone, its heartbeat loop's `WHERE claim_fingerprint=%s` matched
    no rows; within STRANDED_AFTER_S the recovery scan considered the
    milestone stranded again — boomerang race that ended in two
    containers running the same milestone with two competing pushes.
    The new WHERE clause only claims rows that are (a) unclaimed,
    (b) already held by THIS container, or (c) genuinely stranded
    (heartbeat older than STRANDED_AFTER_S). A live foreign claim
    returns False so the caller bails out cleanly.
    """
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute(
                f"""
                UPDATE milestones
                   SET claim_fingerprint = %s,
                       claimed_at        = NOW(),
                       heartbeat_at      = NOW()
                 WHERE id = %s
                   AND (
                        claim_fingerprint IS NULL
                     OR claim_fingerprint = %s
                     OR heartbeat_at IS NULL
                     OR heartbeat_at < NOW() - (INTERVAL '1 second' * {int(STRANDED_AFTER_S)})
                   )
                RETURNING id
                """,
                (CONTAINER_FINGERPRINT, milestone_id, CONTAINER_FINGERPRINT),
            )
            row = cur.fetchone()
            if not row:
                _log.warning(
                    "[heartbeat] claim_milestone(%s) refused — another "
                    "container holds a live claim",
                    milestone_id,
                )
                return False
        return True
    except Exception as e:
        _log.warning("[heartbeat] claim_milestone(%s) failed: %s", milestone_id, e)
        return False
