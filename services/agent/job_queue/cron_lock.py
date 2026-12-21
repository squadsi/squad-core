"""Per-cron leader election so 3 worker containers don't all fire
the same scheduled job at the same instant.

Live observation 2026-05-25: `cron:sweep_auto_approvals()` and
`cron:resume_pending_retries()` fire 3 times at the same timestamp
on the EB worker fleet — once per container. Each fire is cheap
(`checked=0 fired=0 elapsed_ms=0`) but adds up: 3× redundant
DB queries on every cron tick, multiplied across N crons. With
6 crons firing every 30s on 3 workers, that's ~360 extra DB
round-trips per hour.

ARQ doesn't natively de-duplicate cron across worker replicas —
each replica has its own scheduler that fires independently.

Fix: a postgres-based TTL lock. The FIRST worker to call
`try_acquire_cron_lock(name)` on a tick wins; the other 2 see
the lock and return immediately. The lock has a TTL slightly
longer than the cron interval so the next tick can acquire
cleanly even if the holder crashes mid-run.

Implementation: reuses the existing `system_locks` table from
`v2/recovery_agent.py::_ensure_system_locks_table` — same shape,
same eviction semantics (`renewed_at < NOW() - INTERVAL '..'`),
just keyed by per-cron name instead of the single
`recovery_agent.leader` name.
"""
from __future__ import annotations

import os
import socket
import uuid as _uuid

# Stable fingerprint per process. Built once at import; reused for
# every lock attempt this process makes. Two containers in the same
# pod produce different fingerprints (different PIDs + random UUIDs).
_PROCESS_FP = (
    os.getenv("CONTAINER_FINGERPRINT")
    or f"{socket.gethostname()}-{os.getpid()}-{_uuid.uuid4().hex[:8]}"
)


def try_acquire_cron_lock(name: str, ttl_seconds: int = 60) -> bool:
    """Try to acquire a per-cron-name leader lock.

    Returns True if this caller is the leader for this tick (other
    workers should skip), False if another worker already holds it
    (this caller should return early).

    `name` should be the cron function name (e.g.
    `"sweep_auto_approvals"`). `ttl_seconds` should be slightly
    longer than the cron's interval — if the holder crashes mid-run,
    the lock auto-expires after this many seconds and the next tick
    can acquire on any worker.

    Best-effort: any DB error returns True so legacy behavior
    (everyone runs the cron) is preserved. Better to over-run a cron
    than to silently never run it because the locks table is broken.

    The lock is RELEASED implicitly by TTL expiry — we don't explicitly
    unlock at the end of the cron. This keeps the API minimal and
    avoids the "what if the cron crashes" question. The cost is that
    holder runs need to be SHORTER than ttl_seconds; pad accordingly.
    """
    # Don't share storage with the recovery agent's leader lock —
    # different name namespace.
    lock_name = f"cron:{name}"
    try:
        # The system_locks table is created by recovery_agent's
        # _ensure_system_locks_table on agent boot. The worker
        # container also imports v2/heartbeat which calls
        # _ensure_locks_once at import time. If both are missing in
        # some boot order, the cron will exception out → we return
        # True (legacy: all workers run).
        import db
        with db.get_cursor() as cur:
            cur.execute(
                """
                INSERT INTO system_locks (name, holder, acquired_at, renewed_at)
                VALUES (%s, %s, NOW(), NOW())
                ON CONFLICT (name) DO UPDATE
                  SET holder = EXCLUDED.holder,
                      acquired_at = NOW(),
                      renewed_at = NOW()
                  WHERE system_locks.renewed_at < NOW() - (INTERVAL '1 second' * %s)
                     OR system_locks.holder = %s
                RETURNING holder
                """,
                (lock_name, _PROCESS_FP, ttl_seconds, _PROCESS_FP),
            )
            row = cur.fetchone()
            return bool(row) and row.get("holder") == _PROCESS_FP
    except Exception as e:  # noqa: BLE001
        # Fail-open: if the lock query fails for any reason, let the
        # cron run. Better than silently never running a critical
        # sweep (zombie_sweep, recovery sweeps) because of a transient
        # DB blip.
        print(
            f"[cron_lock] {lock_name}: lock attempt failed "
            f"({type(e).__name__}: {str(e)[:120]}) — running anyway",
            flush=True,
        )
        return True


def cron_lock_name(name: str) -> str:
    """Helper for tests / observability. Returns the namespaced lock
    key used inside `system_locks`."""
    return f"cron:{name}"
