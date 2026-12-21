"""job_queue/durable_runner.py — the worker-side claim loop for the durable
agent queue (week-3 items 6 + 7).

Runs ONLY in the `worker` container (arq process): started from
job_queue/worker.py:startup, drained from :shutdown. The web never runs it.

Per claimed job:
  * a heartbeat task extends the lease every SQ_JOB_HEARTBEAT_S (10s); if the
    CAS finds the lease gone (another worker took it after expiry) the handler
    task is cancelled immediately — it must not keep doing work it no longer owns.
  * the handler gets a JobContext: `ctx.checkpoint` (last committed step),
    `await ctx.save(cp)` (commit a step; raises LeaseLost on CAS failure),
    `ctx.stopping` (drain requested → finish/checkpoint the current step,
    then `raise JobInterrupted`), `await ctx.sleep(s)` (wakes on drain).
  * outcome → complete / fail(retry w/ backoff | dead) / release (drain).

Drain (SIGTERM, worker-drain on): stop claiming → set stopping on every
running job → wait up to SQ_WORKER_DRAIN_TIMEOUT_S for the current step to
checkpoint → cancel stragglers → RELEASE every lease still held, so the job is
re-claimable within one poll (seconds) by the next container.
"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Awaitable, Callable, Optional

from job_queue import durable as dq

_logger = dq._logger


class JobInterrupted(Exception):
    """Raised by a handler that stopped early because of drain. The runner
    releases the lease (checkpoint kept) instead of failing the job."""


class PermanentJobError(Exception):
    """Non-retryable failure → straight to dead-letter."""


Handler = Callable[[dict, "JobContext"], Awaitable[Any]]
_HANDLERS: dict[str, Handler] = {}


def register(job_type: str) -> Callable[[Handler], Handler]:
    def deco(fn: Handler) -> Handler:
        _HANDLERS[job_type] = fn
        return fn
    return deco


def handlers() -> dict[str, Handler]:
    return dict(_HANDLERS)


def drain_timeout_s() -> int:
    return dq._int_env("SQ_WORKER_DRAIN_TIMEOUT_S", 60, 1, 600)


async def wait_event(ev: asyncio.Event, timeout: float) -> bool:
    """Wait for `ev` up to `timeout` seconds; True if it fired."""
    if ev.is_set():
        return True
    waiter = asyncio.ensure_future(ev.wait())
    done, _ = await asyncio.wait({waiter}, timeout=max(0.0, timeout))
    if not done:
        waiter.cancel()
    return bool(done)


class JobContext:
    def __init__(self, job: dict, owner: str, store=dq):
        self.job = job
        self.job_id: str = job["id"]
        self.owner = owner
        self.checkpoint: dict = dict(job.get("checkpoint") or {})
        self.stopping = asyncio.Event()
        self.lease_lost = False
        self._store = store
        self.lease = dq.lease_for(job.get("job_type") or "", job.get("mode") or dq.MODE_EXEC)

    @property
    def payload(self) -> dict:
        return dict(self.job.get("payload") or {})

    @property
    def resumed(self) -> bool:
        return bool(self.checkpoint) or int(self.job.get("attempts") or 1) > 1

    async def save(self, checkpoint: dict, *, progress: int | None = None,
                   message: str | None = None) -> None:
        ok = await asyncio.to_thread(self._store.save_checkpoint, self.job_id,
                                     self.owner, checkpoint, progress, message,
                                     self.lease)
        if not ok:
            self.lease_lost = True
            raise dq.LeaseLost(f"checkpoint CAS failed for {self.job_id}")
        self.checkpoint = dict(checkpoint)

    async def sleep(self, seconds: float) -> None:
        """Sleep that returns early when drain starts."""
        await wait_event(self.stopping, seconds)

    def check_stop(self) -> None:
        if self.stopping.is_set():
            raise JobInterrupted("drain requested")


def job_cost_scope(job: dict):
    """cost.context scope for one durable job: source=durable:<type> plus the
    ids carried by the job row (tenant_id, project_id), its metadata.attr
    snapshot (enqueuer's context) and its payload. Never raises."""
    from cost import context as _cc  # noqa: PLC0415
    try:
        ids: dict = {}
        meta = job.get("metadata") or {}
        if isinstance(meta, str):
            meta = json.loads(meta or "{}")
        ids.update(_cc.ids_from_mapping(meta))
        ids.update({k: v for k, v in _cc.ids_from_mapping(job.get("payload") or {}).items()
                    if k not in ids})
        for k in ("tenant_id", "project_id"):
            v = (job.get(k) or "").strip() if isinstance(job.get(k), str) else job.get(k)
            if v and not ids.get(k):
                ids.update(_cc.ids_from_mapping({k: v}))
        return _cc.entry_scope(f"durable:{job.get('job_type') or '?'}", ids)
    except Exception as e:  # noqa: BLE001
        _logger.debug(f"[durable] cost scope failed: {e}")
        return _cc.entry_scope(f"durable:{job.get('job_type') or '?'}", {})


def job_session_bind_on() -> bool:
    """job-session-bind (default on; off = as before). Audit 2026-11-23 (owner, DM D0B2XF1HEKC): the final
    «✅ خلص sso#63 / acmeapp#146» of spec_3cc29b1a was posted into the thread of spec_27151e60 — a durable
    spec.pipeline job never bound its own session, so every send of the job resolved "the owner's newest
    session in this chat" (request_anchor.resolve_session_sync fallback) = the OTHER request's thread."""
    return True


async def _bound_to_request(handler: Handler, job: dict, ctx: "JobContext"):
    """Run the handler with the job's own request session bound (payload sid): every message the job sends
    threads under ITS request, never under another running request of the same person. The binding lives in
    this task's context only (a copy), so it never leaks into the runner loop or another job."""
    sid = str(((getattr(ctx, "payload", None) or job.get("payload") or {}) or {}).get("sid") or "").strip()
    if sid and job_session_bind_on():
        try:
            from v2 import request_anchor as _ra  # noqa: PLC0415
            _ra.bind_session(sid)        # first, so a failing audience/name lookup below still threads right
            from v2.customer_outbound import bind_job  # noqa: PLC0415
            bind_job(sid, job.get("tenant_id"))   # SYNC on purpose: context vars must be set IN this task
        except Exception as e:  # noqa: BLE001 — never block the job on the binding
            dq._logger.warning(f"[durable] session bind failed job={job.get('id')}: {type(e).__name__}")
    return await handler(job, ctx)


def _short(cp: dict | None) -> str:
    s = json.dumps(cp or {}, default=str, separators=(",", ":"))
    return s if len(s) <= 160 else s[:157] + "..."


class Runner:
    def __init__(self, *, owner: str | None = None, concurrency: int | None = None,
                 shadow_concurrency: int | None = None, poll_s: float = 2.0,
                 store=dq, registry: dict[str, Handler] | None = None,
                 stats_every_s: float = 60.0):
        self.owner = owner or dq.make_owner()
        self.concurrency = concurrency or dq._int_env("SQ_DURABLE_CONCURRENCY", 4, 1, 64)
        self.shadow_concurrency = shadow_concurrency or dq._int_env(
            "SQ_DURABLE_SHADOW_CONCURRENCY", 16, 1, 256)
        self.poll_s = poll_s
        self.store = store
        self._registry = registry
        self.stats_every_s = stats_every_s
        self._running: dict[str, tuple[asyncio.Task, JobContext]] = {}
        self._stop_claiming = asyncio.Event()
        self._main: Optional[asyncio.Task] = None
        self.counters = {"claimed": 0, "completed": 0, "retried": 0, "dead": 0,
                         "released": 0, "lease_lost": 0, "resumed": 0}

    # ── lifecycle ───────────────────────────────────────────────────────
    def start(self) -> asyncio.Task:
        if self._main is None or self._main.done():
            self._main = asyncio.create_task(self.run_forever(), name="durable_runner")
        return self._main

    @property
    def registry(self) -> dict[str, Handler]:
        return self._registry if self._registry is not None else _HANDLERS

    def _running_by_mode(self, m: str) -> int:
        return sum(1 for _, (_, ctx) in self._running.items()
                   if (ctx.job.get("mode") or dq.MODE_EXEC) == m)

    async def run_forever(self) -> None:
        dq._log("runner_started", owner=self.owner, concurrency=self.concurrency,
                mode=dq.mode(), lease_s=dq.lease_s(), heartbeat_s=dq.heartbeat_s())
        last_stats = 0.0
        while not self._stop_claiming.is_set():
            try:
                claimed = await self.poll_once()
                now = time.monotonic()
                if now - last_stats >= self.stats_every_s:
                    last_stats = now
                    await self._log_stats()
                if not claimed:
                    await wait_event(self._stop_claiming, self.poll_s)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                _logger.warning(f"[durable] poll_error error={type(e).__name__}: {str(e)[:200]}")
                await asyncio.sleep(min(10.0, self.poll_s * 3))

    async def poll_once(self) -> int:
        """Claim what fits (exec + shadow pools separately) and spawn them."""
        if self._stop_claiming.is_set():
            return 0
        n = 0
        known = list(self.registry.keys())
        for m, cap in ((dq.MODE_EXEC, self.concurrency),
                       (dq.MODE_SHADOW, self.shadow_concurrency)):
            free = cap - self._running_by_mode(m)
            if free <= 0:
                continue
            jobs = await asyncio.to_thread(self.store.claim, self.owner, free,
                                           job_mode=m, types=known)
            for job in jobs:
                n += 1
                self._spawn(job)
        return n

    def _spawn(self, job: dict) -> None:
        if job["id"] in self._running:
            # Our OWN lease expired (loop stalled past it) and our claim just
            # re-took it: the original execution is still running here — never
            # start a second one. The claim simply renewed the lease.
            dq._log("reclaimed_own", job=job["id"], owner=self.owner)
            return
        ctx = JobContext(job, self.owner, store=self.store)
        self.counters["claimed"] += 1
        if job.get("prev_status") == dq.STATUS_LEASED and job.get("prev_owner"):
            dq._log("lease_takeover", job=job["id"], type=job.get("job_type"),
                    prev_owner=job.get("prev_owner"), owner=self.owner,
                    attempts=job.get("attempts"))
        if ctx.resumed:
            self.counters["resumed"] += 1
            dq._log("resumed", job=job["id"], type=job.get("job_type"),
                    attempts=job.get("attempts"), checkpoint=_short(ctx.checkpoint))
        else:
            dq._log("claimed", job=job["id"], type=job.get("job_type"),
                    owner=self.owner, mode=job.get("mode"))
        task = asyncio.create_task(self._execute(job, ctx), name=f"durable:{job['id']}")
        self._running[job["id"]] = (task, ctx)
        task.add_done_callback(lambda _t, _id=job["id"]: self._running.pop(_id, None))

    async def _heartbeat(self, ctx: JobContext, work: asyncio.Task) -> None:
        fails = 0
        hb = dq.heartbeat_s()
        first = ctx.lease != dq.lease_s()   # long-lease types: extend at once
        while not work.done():
            if not first:
                await asyncio.sleep(hb)
            first = False
            if work.done():
                return
            try:
                ok = await asyncio.to_thread(self.store.heartbeat, ctx.job_id, self.owner,
                                             ctx.lease)
                fails = 0
            except Exception as e:  # noqa: BLE001 — DB blip: retry; a lease we
                fails += 1          # can't renew for a whole lease is lost.
                _logger.warning(f"[durable] heartbeat_error job={ctx.job_id} "
                                f"fails={fails} error={str(e)[:160]}")
                ok = fails * hb < ctx.lease
            if not ok:
                ctx.lease_lost = True
                self.counters["lease_lost"] += 1
                dq._log("lease_lost", job=ctx.job_id, owner=self.owner)
                work.cancel()
                return

    async def _execute(self, job: dict, ctx: JobContext) -> None:
        jid = job["id"]
        jtype = job.get("job_type") or ""
        if int(job.get("attempts") or 0) > int(job.get("max_attempts") or dq.default_max_attempts()):
            await asyncio.to_thread(self.store.mark_dead, jid, self.owner,
                                    "max attempts exceeded (lease expired repeatedly)")
            self.counters["dead"] += 1
            dq._log("dead", job=jid, type=jtype, reason="attempts_exhausted_on_reclaim")
            return
        handler = self.registry.get(jtype)
        if handler is None:
            await asyncio.to_thread(self.store.mark_dead, jid, self.owner,
                                    f"no handler for job_type={jtype}")
            self.counters["dead"] += 1
            dq._log("dead", job=jid, type=jtype, reason="no_handler")
            return
        token = dq._IN_JOB.set(jid)
        # Cost attribution (2026-10-26): the work task copies this context,
        # so every LLM call the handler makes lands on the job's tenant /
        # project / spec (jobs row + metadata.attr + payload ids).
        _cscope = job_cost_scope(job)
        _cscope.__enter__()
        try:
            work = asyncio.create_task(_bound_to_request(handler, job, ctx), name=f"durable-work:{jid}")
        finally:
            _cscope.__exit__(None, None, None)
            dq._IN_JOB.reset(token)
        hb = asyncio.create_task(self._heartbeat(ctx, work), name=f"durable-hb:{jid}")
        t0 = time.monotonic()
        outcome = await self._await_work(work, ctx)
        hb.cancel()
        await self._settle(jid, jtype, ctx, outcome, round(time.monotonic() - t0, 1))

    async def _await_work(self, work: asyncio.Task, ctx: JobContext) -> str:
        """Run the handler to an outcome string. Cancellation of THIS task
        (drain timeout) or of the work (lease lost) both land here."""
        try:
            await asyncio.shield(work)
            return "done"
        except asyncio.CancelledError:
            if not work.done():
                work.cancel()
                await asyncio.wait({work}, timeout=30)
            outcome = "lease_lost" if ctx.lease_lost else "interrupted"
            _logger.info(f"[durable] work_cancelled job={ctx.job_id} outcome={outcome}")
            return outcome
        except JobInterrupted:
            _logger.info(f"[durable] work_interrupted job={ctx.job_id}")
            return "interrupted"
        except dq.LeaseLost:
            _logger.warning(f"[durable] work_lease_lost job={ctx.job_id}")
            return "lease_lost"
        except PermanentJobError as e:
            _logger.warning(f"[durable] work_permanent_error job={ctx.job_id} error={e}")
            return "permanent:" + str(e)[:300]
        except Exception as e:  # noqa: BLE001
            _logger.warning(f"[durable] work_error job={ctx.job_id} "
                            f"error={type(e).__name__}: {str(e)[:300]}")
            return f"error:{type(e).__name__}: {str(e)[:300]}"

    async def _settle(self, jid: str, jtype: str, ctx: JobContext, outcome: str,
                      dur: float) -> None:
        try:
            await self._settle_inner(jid, jtype, ctx, outcome, dur)
        except Exception as e:  # noqa: BLE001 — a lost settle is recovered by
            _logger.warning(f"[durable] settle_error job={jid} error={str(e)[:200]}")  # lease expiry

    async def _settle_inner(self, jid: str, jtype: str, ctx: JobContext,
                            outcome: str, dur: float) -> None:
        if outcome == "done":
            if await asyncio.to_thread(self.store.complete, jid, self.owner, "ok"):
                self.counters["completed"] += 1
                dq._log("completed", job=jid, type=jtype, secs=dur)
            else:
                self.counters["lease_lost"] += 1
                dq._log("complete_lost", job=jid, type=jtype, secs=dur)
        elif outcome == "lease_lost":
            dq._log("abandoned", job=jid, type=jtype, reason="lease_lost", secs=dur)
        elif outcome == "interrupted":
            ok = await asyncio.to_thread(self.store.release, jid, self.owner)
            self.counters["released"] += 1
            dq._log("released", job=jid, type=jtype, ok=ok,
                    checkpoint=_short(ctx.checkpoint), secs=dur)
        else:
            retryable = not outcome.startswith("permanent:")
            st = await asyncio.to_thread(self.store.fail, jid, self.owner,
                                         outcome, retryable=retryable)
            if st == dq.STATUS_DEAD:
                self.counters["dead"] += 1
                dq._log("dead", job=jid, type=jtype, error=outcome[:200])
            else:
                self.counters["retried"] += 1
                dq._log("retry", job=jid, type=jtype, status=st, error=outcome[:200])

    # ── drain (item 7) ───────────────────────────────────────────────────
    async def drain(self, timeout_s: float | None = None) -> dict:
        """Stop claiming, let current steps checkpoint, release leases."""
        timeout_s = drain_timeout_s() if timeout_s is None else timeout_s
        self._stop_claiming.set()
        running = list(self._running.values())
        dq._log("drain_start", owner=self.owner, running=len(running),
                timeout_s=timeout_s, release=True)
        for _task, ctx in running:
            ctx.stopping.set()
        tasks = [t for t, _ in running]
        if tasks:
            _done, pending = await asyncio.wait(tasks, timeout=timeout_s)
            for t in pending:
                t.cancel()
            if pending:
                await asyncio.wait(pending, timeout=15)
        if self._main and not self._main.done():
            self._main.cancel()
        dq._log("drain_done", owner=self.owner, counters=self.counters)
        return {"running": len(running), "released": self.counters["released"],
                "mode": "release"}

    async def _log_stats(self) -> None:
        try:
            s = await asyncio.to_thread(self.store.stats)
            dq._log("stats", running=len(self._running), **s)
        except Exception as e:  # noqa: BLE001
            _logger.warning(f"[durable] stats_error error={str(e)[:160]}")


# ── process-wide singleton (worker container) ───────────────────────────

_RUNNER: Optional[Runner] = None


def start_runner() -> Optional[Runner]:
    """No-op unless durable-queue is shadow/on. Registers the handlers."""
    global _RUNNER
    if not dq.enabled():
        _logger.info("[durable] runner SKIPPED (durable queue off)")
        return None
    from job_queue import durable_handlers  # noqa: F401,PLC0415 — registers handlers
    if dq.executes():
        # Phase 2: the spec pipeline now runs HERE, so this container must
        # heartbeat its milestone claims / session kickoff locks (v2/heartbeat)
        # exactly like the web did — else recovery would call them stranded.
        from v2.heartbeat import start_heartbeat_task  # noqa: PLC0415
        start_heartbeat_task()
    if _RUNNER is None:
        _RUNNER = Runner()
    _RUNNER.start()
    return _RUNNER


def release_container_claims() -> dict:
    """After a drain in exec mode: hand this container's session kickoff locks
    and milestone claims back, so the next worker's resume can claim them in
    seconds instead of waiting out the 600s stale TTLs."""
    import db  # noqa: PLC0415
    from v2.heartbeat import container_fingerprint, release_all_session_kickoffs  # noqa: PLC0415
    kick = release_all_session_kickoffs()
    with db.get_cursor() as cur:
        cur.execute(
            "UPDATE milestones SET claim_fingerprint = NULL "
            "WHERE claim_fingerprint = %s AND status IN ('planning', 'executing')",
            (container_fingerprint(),),
        )
        ms = cur.rowcount or 0
    return {"kickoff_locks": kick, "milestone_claims": ms}


def start_runner_safely() -> None:
    """arq worker startup hook — never blocks/aborts worker startup."""
    try:
        runner = start_runner()
    except Exception as e:  # noqa: BLE001
        _logger.error(f"[durable] runner FAILED to start: {type(e).__name__}: {e}")
        return
    if runner is not None and dq.executes():
        try:  # merges whose webhook was lost while the agent restarted
            from initiatives import merge_sync  # noqa: PLC0415
            merge_sync.schedule_sweep()
        except Exception as e:  # noqa: BLE001
            _logger.warning(f"[durable] merge sweep not scheduled: {type(e).__name__}")


async def drain_runner(timeout_s: float | None = None) -> dict:
    if _RUNNER is None:
        return {"running": 0, "released": 0, "mode": "none"}
    return await _RUNNER.drain(timeout_s)


async def drain_all(stop_legacy_poller: Callable[[float], Any]) -> None:
    """arq worker shutdown hook (item 7): drain the durable runner (stop
    claiming → current step checkpoints → leases RELEASED so the next
    container resumes in seconds) CONCURRENTLY with the legacy background.jobs
    poller drain (100s), so the total stays inside stop_grace_period (120s)."""
    async def _durable() -> None:
        try:
            _logger.info(f"[durable] drained: {await drain_runner()}")
            if dq.executes():
                _logger.info(f"[durable] released: {await asyncio.to_thread(release_container_claims)}")
        except Exception as e:  # noqa: BLE001
            _logger.warning(f"[durable] drain error (non-fatal): {e}")

    async def _legacy() -> None:
        try:
            await asyncio.to_thread(stop_legacy_poller, 100.0)
        except Exception as e:  # noqa: BLE001
            _logger.warning(f"[worker] background.jobs drain error (non-fatal): {e}")

    await asyncio.gather(_durable(), _legacy())
