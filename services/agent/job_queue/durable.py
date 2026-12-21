"""job_queue/durable.py — durable Postgres job queue for agent work (week-3 item 6).

ONE queue, not a parallel system: agent jobs live in the existing `jobs` table
(the background.jobs repo-setup poller's table) under `queue='agent'`, with lease /
idempotency / retry / checkpoint columns added by alembic 088. Agent statuses
(queued / leased / completed / dead / cancelled) are disjoint from the legacy
pending / running, so the legacy poller + its 30-min stuck sweep can never
touch an agent row (and its queries also filter `queue IS NULL`).

Guarantees (all enforced in SQL, not in process memory):
  * enqueue is idempotent — UNIQUE (idempotency_key) WHERE queue='agent';
    a duplicate enqueue returns the existing row (`_dedup=True`).
  * claim is exclusive — UPDATE … WHERE id IN (SELECT … FOR UPDATE SKIP LOCKED);
    the same statement re-claims rows whose lease EXPIRED (crashed owner).
  * every owner-side write (heartbeat / checkpoint / complete / fail /
    release) is a compare-and-swap on (lease_owner, status='leased'): a worker
    that lost its lease can never overwrite the new owner's progress.
  * bounded retries with exponential backoff + jitter, then `dead` (dead-letter).

Never raises into callers for enqueue-side helpers used on the request path
(`enqueue_shadow`); the core primitives DO raise so the runner can react.
"""
from __future__ import annotations

import contextvars
import os
import socket
import uuid
from typing import Any, Iterable, Optional

from observability.logging import get_logger

_logger = get_logger("squadcode.durable")

QUEUE = "agent"
STATUS_QUEUED = "queued"
STATUS_LEASED = "leased"
STATUS_COMPLETED = "completed"
STATUS_DEAD = "dead"
STATUS_CANCELLED = "cancelled"
ACTIVE_STATUSES = (STATUS_QUEUED, STATUS_LEASED)
TERMINAL_STATUSES = (STATUS_COMPLETED, STATUS_DEAD, STATUS_CANCELLED)

MODE_SHADOW = "shadow"
MODE_EXEC = "exec"

# Set while a coroutine runs INSIDE the durable runner (value = job id). The
# phase-2 chokepoints read it: outside a job + durable-queue on → enqueue;
# inside a job → run the real body.
_IN_JOB: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "sq_durable_job", default=None)


class LeaseLost(RuntimeError):
    """This worker no longer owns the job (lease expired + re-claimed)."""


# ── flags ────────────────────────────────────────────────────────────────

def _int_env(name: str, default: int, floor: int, ceil: int | None = None) -> int:
    raw = (os.getenv(name, "") or "").strip()
    v = int(raw) if raw.isdigit() else default
    v = max(floor, v)
    return min(v, ceil) if ceil is not None else v


def mode() -> str:
    """off (default) | shadow | on."""
    return "on"


def enabled() -> bool:
    return mode() != "off"


def executes() -> bool:
    """Phase 2+: the queue (not the legacy in-process path) executes."""
    return mode() == "on"


def canary_tenants() -> frozenset[str]:
    """SQ_DURABLE_QUEUE_TENANTS: comma list. When set with mode=on, ONLY these
    tenants' work routes to the queue; everyone else stays on the legacy path
    (recorded in shadow). Empty = all tenants."""
    raw = os.getenv("SQ_DURABLE_QUEUE_TENANTS", "") or ""
    return frozenset(t.strip() for t in raw.split(",") if t.strip())


def mode_for(tenant_id: str | None) -> str:
    """Effective mode for one tenant's work (canary-aware)."""
    m = mode()
    if m == "on":
        canary = canary_tenants()
        if canary and (tenant_id or "") not in canary:
            return "shadow"
    return m


def lease_s() -> int:
    return _int_env("SQ_JOB_LEASE_S", 30, 5, 3600)


# Exec spec jobs run the real pipeline, whose (legacy) sync calls can stall
# the event loop for a while; give them a longer lease so a slow tick never
# looks like a dead owner. The worker deadman (SQ_WORKER_DEADMAN_SEC=240)
# exits a truly wedged process, after which the lease expires and resumes.
_LONG_LEASE_TYPES = frozenset({"spec.pipeline", "spec.todo", "spec.finalize"})


def lease_for(job_type: str, job_mode: str = MODE_EXEC) -> int:
    if job_type in _LONG_LEASE_TYPES and job_mode == MODE_EXEC:
        return _int_env("SQ_JOB_LEASE_SPEC_S", 180, 30, 3600)
    return lease_s()


def heartbeat_s() -> int:
    # at least 3 beats per lease, so one slow beat never loses the lease
    return max(1, min(_int_env("SQ_JOB_HEARTBEAT_S", 10, 1), lease_s() // 3))


def default_max_attempts() -> int:
    return _int_env("SQ_JOB_MAX_ATTEMPTS", 5, 1, 50)


def backoff_base_s() -> int:
    return _int_env("SQ_JOB_BACKOFF_BASE_S", 15, 1)


def backoff_cap_s() -> int:
    return _int_env("SQ_JOB_BACKOFF_CAP_S", 600, 1)


def in_durable_job() -> bool:
    return _IN_JOB.get() is not None


def current_job_id() -> Optional[str]:
    return _IN_JOB.get()


def make_owner() -> str:
    """Per-PROCESS worker identity. A restarted container gets a new one, so
    an expired lease from the previous incarnation is never mistaken for ours."""
    base = (os.getenv("SQ_CONTAINER_FINGERPRINT", "") or "").strip() or socket.gethostname()
    return f"w_{base[:24]}_{os.getpid()}_{uuid.uuid4().hex[:8]}"


def _json(v: Any):
    from psycopg2.extras import Json  # noqa: PLC0415
    return Json(v if v is not None else {})


def _cursor():
    import db  # noqa: PLC0415 — late import: tests monkeypatch db
    return db.get_cursor()


# ── producer side ────────────────────────────────────────────────────────

def _attribution_for_job(tenant_id: str, payload: dict | None) -> dict:
    """Cost attribution carried by the job (jobs.metadata.attr): the enqueuer's
    billing context, overlaid by the payload's own ids. The worker re-enters
    it (durable_runner) so the job's LLM calls land on the right tenant /
    project / spec. Ids only. Never raises."""
    try:
        from cost import context as _cc  # noqa: PLC0415
        attr = _cc.attribution_snapshot()
        attr.update(_cc.ids_from_mapping(payload or {}))
        if tenant_id:
            attr["tenant_id"] = tenant_id
        return attr
    except Exception as e:  # noqa: BLE001
        _logger.debug(f"[durable] attribution snapshot failed: {e}")
        return {}


def enqueue(
    job_type: str,
    payload: dict | None,
    *,
    idempotency_key: str,
    tenant_id: str = "",
    workspace_id: str = "",
    project_id: str | None = None,
    job_mode: str = MODE_EXEC,
    max_attempts: int | None = None,
    delay_s: float = 0,
) -> dict:
    """Insert a job row BEFORE any work starts. Idempotent on
    `idempotency_key`: a duplicate returns the existing row with `_dedup=True`.
    Raises on DB error (callers on the request path use enqueue_shadow)."""
    if not idempotency_key:
        raise ValueError("durable.enqueue: idempotency_key is required")
    jid = f"aj_{uuid.uuid4().hex[:20]}"
    attr = _attribution_for_job(tenant_id, payload)
    with _cursor() as cur:
        cur.execute(
            """
            INSERT INTO jobs (id, tenant_id, workspace_id, project_id, job_type,
                              status, progress, message, metadata,
                              queue, idempotency_key, payload, attempts,
                              max_attempts, run_after, mode, checkpoint,
                              created_at, updated_at)
            VALUES (%s, %s, %s, %s, %s,
                    'queued', 0, '', %s::jsonb,
                    'agent', %s, %s, 0,
                    %s, NOW() + make_interval(secs => %s), %s, '{}'::jsonb,
                    NOW(), NOW())
            ON CONFLICT (idempotency_key) WHERE queue = 'agent' DO NOTHING
            RETURNING *
            """,
            (jid, tenant_id or "", workspace_id or "", project_id, job_type,
             _json({"attr": attr} if attr else {}),
             idempotency_key, _json(payload or {}),
             int(max_attempts or default_max_attempts()), float(delay_s or 0),
             job_mode),
        )
        row = cur.fetchone()
        if row:
            out = dict(row)
            out["_dedup"] = False
            _log("enqueued", job=out["id"], type=job_type, key=idempotency_key,
                 mode=job_mode)
            return out
        cur.execute(
            "SELECT * FROM jobs WHERE queue = 'agent' AND idempotency_key = %s",
            (idempotency_key,),
        )
        existing = cur.fetchone()
    out = dict(existing) if existing else {"id": None}
    out["_dedup"] = True
    _log("dedup", job=out.get("id"), type=job_type, key=idempotency_key,
         status=out.get("status"))
    return out


def generation_key(prefix: str) -> str:
    """Idempotency key that dedups while a job for `prefix` is ACTIVE but
    allows a fresh run once the previous one finished: `<prefix>#<n>` where n =
    number of FINISHED jobs under the prefix. Two concurrent producers compute
    the same n → the second is a dedup (the duplicate-approval race)."""
    with _cursor() as cur:
        cur.execute(
            """
            SELECT COUNT(*) AS n FROM jobs
             WHERE queue = 'agent'
               AND left(idempotency_key, %s) = %s
               AND status IN ('completed', 'dead', 'cancelled')
            """,
            (len(prefix) + 1, prefix + "#"),
        )
        row = cur.fetchone()
    return f"{prefix}#{int(dict(row).get('n') or 0) if row else 0}"


def enqueue_shadow(job_type: str, payload: dict | None, *, idempotency_key: str,
                   tenant_id: str = "", workspace_id: str = "",
                   project_id: str | None = None) -> Optional[dict]:
    """Shadow record (durable-queue shadow, or a non-canary tenant under
    on). NEVER raises (it sits on the live legacy path), never changes what
    executes."""
    if mode_for(tenant_id) != "shadow":
        return None
    try:
        return enqueue(job_type, payload, idempotency_key=idempotency_key,
                       tenant_id=tenant_id, workspace_id=workspace_id,
                       project_id=project_id, job_mode=MODE_SHADOW)
    except Exception as e:  # noqa: BLE001
        _logger.warning(f"[durable] shadow_enqueue_failed type={job_type} "
                        f"key={idempotency_key} error={type(e).__name__}: {str(e)[:160]}")
        return None


# ── consumer side (owner-CAS on every write) ─────────────────────────────

def claim(owner: str, limit: int = 1, *, job_mode: str | None = None,
          types: Iterable[str] | None = None) -> list[dict]:
    """Atomically lease up to `limit` ready jobs: queued + due, OR leased
    with an EXPIRED lease (crashed/partitioned owner → resume). Exclusive via
    FOR UPDATE SKIP LOCKED. Each returned row carries `prev_owner` /
    `prev_status` so the runner can log a lease-expiry takeover."""
    if limit <= 0:
        return []
    filt = ""
    params: list[Any] = []
    if job_mode:
        filt += " AND mode = %s"
        params.append(job_mode)
    tlist = list(types or [])
    if tlist:
        filt += " AND job_type = ANY(%s)"
        params.append(tlist)
    with _cursor() as cur:
        cur.execute(
            f"""
            WITH c AS (
                SELECT id, lease_owner AS prev_owner, status AS prev_status
                  FROM jobs
                 WHERE queue = 'agent'
                   AND ((status = 'queued' AND run_after <= NOW())
                        OR (status = 'leased' AND lease_expires_at < NOW()))
                   {filt}
                 ORDER BY run_after NULLS FIRST, created_at
                 LIMIT %s
                 FOR UPDATE SKIP LOCKED
            )
            UPDATE jobs j
               SET status = 'leased',
                   lease_owner = %s,
                   lease_expires_at = NOW() + make_interval(secs => %s),
                   heartbeat_at = NOW(),
                   attempts = j.attempts + 1,
                   started_at = COALESCE(j.started_at, NOW()),
                   updated_at = NOW()
              FROM c
             WHERE j.id = c.id
            RETURNING j.*, c.prev_owner, c.prev_status
            """,
            (*params, int(limit), owner, lease_s()),
        )
        return [dict(r) for r in (cur.fetchall() or [])]


def heartbeat(job_id: str, owner: str, lease: int | None = None) -> bool:
    """Extend the lease. False ⇒ lease lost (someone else owns it now)."""
    with _cursor() as cur:
        cur.execute(
            """
            UPDATE jobs
               SET lease_expires_at = NOW() + make_interval(secs => %s),
                   heartbeat_at = NOW()
             WHERE id = %s AND lease_owner = %s AND status = 'leased'
            RETURNING id
            """,
            (int(lease or lease_s()), job_id, owner),
        )
        return cur.fetchone() is not None


def save_checkpoint(job_id: str, owner: str, checkpoint: dict,
                    progress: int | None = None, message: str | None = None,
                    lease: int | None = None) -> bool:
    """Commit one completed step (CAS on owner). Also extends the lease."""
    with _cursor() as cur:
        cur.execute(
            """
            UPDATE jobs
               SET checkpoint = %s,
                   progress = COALESCE(%s, progress),
                   message = COALESCE(%s, message),
                   lease_expires_at = NOW() + make_interval(secs => %s),
                   heartbeat_at = NOW(),
                   updated_at = NOW()
             WHERE id = %s AND lease_owner = %s AND status = 'leased'
            RETURNING id
            """,
            (_json(checkpoint), progress, (message or None) and message[:500],
             int(lease or lease_s()), job_id, owner),
        )
        return cur.fetchone() is not None


def complete(job_id: str, owner: str, message: str = "") -> bool:
    with _cursor() as cur:
        cur.execute(
            """
            UPDATE jobs
               SET status = 'completed', progress = 100,
                   message = %s, completed_at = NOW(),
                   lease_expires_at = NULL, updated_at = NOW()
             WHERE id = %s AND lease_owner = %s AND status = 'leased'
            RETURNING id
            """,
            ((message or "")[:500], job_id, owner),
        )
        return cur.fetchone() is not None


def fail(job_id: str, owner: str, error: str, *, retryable: bool = True) -> Optional[str]:
    """Record a failed attempt. Retryable + attempts left → back to 'queued'
    with exponential backoff (+ up to 20% jitter); else 'dead' (dead-letter).
    Returns the new status, or None if we no longer own the job."""
    with _cursor() as cur:
        cur.execute(
            """
            UPDATE jobs
               SET status = CASE WHEN %s AND attempts < max_attempts
                                 THEN 'queued' ELSE 'dead' END,
                   run_after = NOW() + make_interval(secs =>
                       LEAST(%s * power(2, GREATEST(attempts - 1, 0)), %s)
                       * (1 + random() * 0.2)),
                   error = %s,
                   lease_owner = NULL, lease_expires_at = NULL,
                   completed_at = CASE WHEN %s AND attempts < max_attempts
                                       THEN NULL ELSE NOW() END,
                   updated_at = NOW()
             WHERE id = %s AND lease_owner = %s AND status = 'leased'
            RETURNING status, attempts, max_attempts
            """,
            (bool(retryable), backoff_base_s(), backoff_cap_s(),
             (error or "")[:2000], bool(retryable), job_id, owner),
        )
        row = cur.fetchone()
        return (dict(row).get("status") if row else None)


def release(job_id: str, owner: str) -> bool:
    """Graceful hand-back (drain/SIGTERM): re-queue NOW, keep the checkpoint,
    and refund the attempt (an interrupted run is not a failure)."""
    with _cursor() as cur:
        cur.execute(
            """
            UPDATE jobs
               SET status = 'queued', lease_owner = NULL, lease_expires_at = NULL,
                   run_after = NOW(), attempts = GREATEST(attempts - 1, 0),
                   updated_at = NOW()
             WHERE id = %s AND lease_owner = %s AND status = 'leased'
            RETURNING id
            """,
            (job_id, owner),
        )
        return cur.fetchone() is not None


def mark_dead(job_id: str, owner: str, error: str) -> bool:
    with _cursor() as cur:
        cur.execute(
            """
            UPDATE jobs SET status = 'dead', error = %s, completed_at = NOW(),
                   lease_owner = NULL, lease_expires_at = NULL, updated_at = NOW()
             WHERE id = %s AND lease_owner = %s AND status = 'leased'
            RETURNING id
            """,
            ((error or "")[:2000], job_id, owner),
        )
        return cur.fetchone() is not None


def cancel(job_id: str, reason: str = "cancelled") -> bool:
    """Operator/customer cancel of a not-yet-finished job (any owner)."""
    with _cursor() as cur:
        cur.execute(
            """
            UPDATE jobs SET status = 'cancelled', error = %s, completed_at = NOW(),
                   lease_owner = NULL, lease_expires_at = NULL, updated_at = NOW()
             WHERE id = %s AND queue = 'agent' AND status IN ('queued', 'leased')
            RETURNING id
            """,
            ((reason or "")[:500], job_id),
        )
        return cur.fetchone() is not None


def cancel_for_initiative(tenant_id: str, initiative_id: str, *, reason: str,
                          job_types: tuple = ()) -> list[dict]:
    """Cancel every QUEUED initiative.* job of one project (archive / terminate:
    escalations, reminders, ticks, plan drafts, repo polls, progress flushes).
    A job already running (leased) is left to finish — every initiative.*
    handler re-checks the project and no-ops on an archived / ended one.
    Tenant-scoped; returns [{id, job_type}]."""
    if not tenant_id or not initiative_id:
        return []
    sql = ("UPDATE jobs SET status = 'cancelled', error = %s, completed_at = NOW(), "
           "lease_owner = NULL, lease_expires_at = NULL, updated_at = NOW() "
           "WHERE queue = 'agent' AND status = 'queued' AND tenant_id = %s "
           "AND job_type LIKE 'initiative.%%' AND payload->>'initiative_id' = %s")
    args: list = [(reason or "")[:500], tenant_id, initiative_id]
    if job_types:
        sql += " AND job_type = ANY(%s)"
        args.append(list(job_types))
    with _cursor() as cur:
        cur.execute(sql + " RETURNING id, job_type", tuple(args))
        rows = [dict(r) for r in cur.fetchall() or []]
    _log("cancelled_for_initiative", tenant=tenant_id, initiative=initiative_id,
         n=len(rows), reason=(reason or "")[:80])
    return rows


def get(job_id: str) -> Optional[dict]:
    with _cursor() as cur:
        cur.execute("SELECT * FROM jobs WHERE id = %s AND queue = 'agent'", (job_id,))
        row = cur.fetchone()
        return dict(row) if row else None


def stats() -> dict:
    """Queue health for logs / admin: counts per status, oldest ready age,
    expired leases (should be ~0 unless a worker just died)."""
    with _cursor() as cur:
        cur.execute(
            """
            SELECT
              COUNT(*) FILTER (WHERE status = 'queued')                       AS queued,
              COUNT(*) FILTER (WHERE status = 'queued' AND run_after <= NOW()) AS ready,
              COUNT(*) FILTER (WHERE status = 'leased')                       AS leased,
              COUNT(*) FILTER (WHERE status = 'leased'
                               AND lease_expires_at < NOW())                  AS expired_leases,
              COUNT(*) FILTER (WHERE status = 'dead')                         AS dead,
              COUNT(*) FILTER (WHERE status = 'completed'
                               AND completed_at > NOW() - INTERVAL '1 hour')  AS completed_1h,
              COALESCE(EXTRACT(EPOCH FROM NOW() - MIN(run_after)
                       FILTER (WHERE status = 'queued' AND run_after <= NOW())), 0)
                                                                              AS oldest_ready_s
              FROM jobs WHERE queue = 'agent'
            """
        )
        row = cur.fetchone()
    return {k: int(v or 0) for k, v in (dict(row) if row else {}).items()}


# ── logging ──────────────────────────────────────────────────────────────

_WARN_EVENTS = frozenset({
    "dead", "lease_lost", "abandoned", "complete_lost", "settle_error",
    "heartbeat_error", "poll_error", "stats_error", "lease_takeover",
})


def _log(event: str, **kw: Any) -> None:
    """One greppable line per event: `[durable] <event> k=v …`."""
    parts = " ".join(f"{k}={v}" for k, v in kw.items() if v is not None)
    msg = f"[durable] {event} {parts}".rstrip()
    if event in _WARN_EVENTS:
        _logger.warning(msg)
    else:
        _logger.info(msg)
