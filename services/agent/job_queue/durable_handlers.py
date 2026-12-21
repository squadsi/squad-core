"""job_queue/durable_handlers.py — handlers for the durable agent queue.

Imported (for its @register side effects) by durable_runner.start_runner.

Phase 1 (durable-queue shadow):
  * internal.noop  — synthetic, side-effect-free proof job (N checkpointed
    steps). Used to prove drain + resume-from-checkpoint in prod without
    touching customer work.
  * spec.pipeline / spec.todo / spec_gen in MODE_SHADOW — OBSERVERS ONLY: the
    legacy in-process path executes; the observer mirrors the session's
    progress into the job checkpoint and completes when the work is done.
    Never sends anything, never writes the session.
"""
from __future__ import annotations

import asyncio
import time

from job_queue import durable as dq
from job_queue.durable_hooks import _v2_data
from job_queue.durable_runner import JobContext, JobInterrupted, PermanentJobError, register
from session_guard import SESSION_TERMINAL_STATES as _TERMINAL

_logger = dq._logger


def _shadow_max_s(job_type: str) -> int:
    if job_type == "spec_gen":
        return dq._int_env("SQ_DURABLE_SHADOW_SPECGEN_MAX_S", 1800, 60)
    return dq._int_env("SQ_DURABLE_SHADOW_MAX_S", 6 * 3600, 60)


def _poll_s() -> int:
    return dq._int_env("SQ_DURABLE_SHADOW_POLL_S", 10, 1)


def _age_s(job: dict) -> float:
    ca = job.get("created_at")
    if not hasattr(ca, "timestamp"):
        return 0.0
    return max(0.0, time.time() - ca.timestamp())


def _session_snapshot(sess: dict) -> dict:
    v2 = _v2_data(sess)
    todo_ids = v2.get("todo_ids") or []
    return {
        "state": sess.get("state") or "",
        "todo_idx": v2.get("todo_idx"),
        "completed": len(v2.get("completed_todos") or []),
        "total": v2.get("total") or len(todo_ids),
    }


def _load_session(sid: str):
    import db  # noqa: PLC0415
    return db.get_v2_session_by_id(sid)


# ── internal.noop — the phase-3 proof job ───────────────────────────────

@register("internal.noop")
async def noop(job: dict, ctx: JobContext) -> None:
    """payload {steps:int, step_s:float}. Each step = sleep (the 'work') then
    a checkpoint that appends {step, owner, at} to history. Resume starts at
    checkpoint.done, so a committed step is never re-run; a step interrupted
    BEFORE its checkpoint is re-run by the next owner (at-least-once per
    step, exactly-once per COMMITTED step)."""
    p = ctx.payload
    steps = max(1, min(int(p.get("steps", 5)), 1000))
    step_s = max(0.0, min(float(p.get("step_s", 1.0)), 300.0))
    hist = list(ctx.checkpoint.get("history") or [])
    start = int(ctx.checkpoint.get("done", 0) or 0)
    if start:
        dq._log("noop_resume", job=ctx.job_id, from_step=start, owner=ctx.owner)
    for i in range(start, steps):
        ctx.check_stop()  # drain → stop at a step BOUNDARY, never mid-step
        await asyncio.sleep(step_s)
        hist.append({"step": i, "owner": ctx.owner, "at": round(time.time(), 3)})
        await ctx.save({"done": i + 1, "history": hist},
                       progress=int(100 * (i + 1) / steps), message=f"step {i + 1}/{steps}")
        dq._log("step", job=ctx.job_id, step=i, of=steps, owner=ctx.owner)


# ── shadow observers (phase 1) ──────────────────────────────────────────

async def _observe(job: dict, ctx: JobContext, *, todo_idx: int | None = None) -> None:
    sid = (ctx.payload.get("sid") or "").strip()
    if not sid:
        raise PermanentJobError("payload.sid missing")
    cap = _shadow_max_s(job.get("job_type") or "")
    first_state = ctx.checkpoint.get("first_state")
    while True:
        sess = await asyncio.to_thread(_load_session, sid)
        if not sess:
            await ctx.save({**ctx.checkpoint, "end": "session_missing"})
            return
        snap = _session_snapshot(sess)
        if first_state is None:
            first_state = snap["state"]
        cp = {**snap, "first_state": first_state}
        if any(ctx.checkpoint.get(k) != v for k, v in cp.items()):
            await ctx.save(cp, message=f"state={snap['state']} todo_idx={snap['todo_idx']}")
        if snap["state"] in _TERMINAL:
            return
        if todo_idx is not None:
            cur = snap["todo_idx"]
            if (isinstance(cur, int) and cur > todo_idx) or snap["completed"] > todo_idx:
                return
        if job.get("job_type") == "spec_gen" and snap["state"] != first_state:
            return
        if _age_s(job) > cap:
            await ctx.save({**cp, "end": "shadow_cap"})
            return
        await ctx.sleep(_poll_s())
        if ctx.stopping.is_set():
            raise JobInterrupted("drain")


@register("spec.pipeline")
async def spec_pipeline(job: dict, ctx: JobContext) -> None:
    if (job.get("mode") or dq.MODE_EXEC) == dq.MODE_SHADOW:
        return await _observe(job, ctx)
    from job_queue.durable_exec import run_spec_pipeline  # noqa: PLC0415
    return await run_spec_pipeline(job, ctx)


@register("spec.todo")
async def spec_todo(job: dict, ctx: JobContext) -> None:
    if (job.get("mode") or dq.MODE_EXEC) == dq.MODE_SHADOW:
        raw = ctx.payload.get("idx")
        idx = raw if isinstance(raw, int) else None
        return await _observe(job, ctx, todo_idx=idx)
    from job_queue.durable_exec import run_spec_todo  # noqa: PLC0415
    return await run_spec_todo(job, ctx)


@register("spec.finalize")
async def spec_finalize(job: dict, ctx: JobContext) -> None:
    from job_queue.durable_exec import run_spec_finalize  # noqa: PLC0415
    return await run_spec_finalize(job, ctx)


def _project_cost(job: dict, ctx, stage: str):
    """Attribute the job's LLM calls to its project (Ops ▸ Projects cost view,
    alembic 100). Payloads of initiative.* jobs carry tenant_id + initiative_id;
    a payload without them runs unattributed (scope is a no-op)."""
    from cost.context import project_scope  # noqa: PLC0415
    p = dict(getattr(ctx, "payload", None) or job.get("payload") or {})
    return project_scope(tenant_id=str(p.get("tenant_id") or "").strip() or None,
                         initiative_id=str(p.get("initiative_id") or "").strip() or None,
                         project_stage=stage)


@register("initiative.escalate")
async def initiative_escalate(job: dict, ctx: JobContext) -> None:
    """Projects: unanswered A question → next level after 24h."""
    from initiatives.escalation import run  # noqa: PLC0415
    with _project_cost(job, ctx, "escalation"):
        return await run(job, ctx)


@register("initiative.inventory")
async def initiative_inventory(job: dict, ctx: JobContext) -> None:
    """Projects Phase 2a: inventory sweep of a continuation
    project — versioned report + proposed code links (initiatives/inventory.py)."""
    from initiatives.inventory import run  # noqa: PLC0415
    with _project_cost(job, ctx, "inventory"):
        return await run(job, ctx)


@register("initiative.touch_check")
async def initiative_touch_check(job: dict, ctx: JobContext) -> None:
    """Projects Phase 2b: a PR touched code linked to an active
    project → inform that project's A / I (initiatives/touch_alerts.py)."""
    from initiatives.touch_alerts import run  # noqa: PLC0415
    return await run(job, ctx)


@register("initiative.design_check")
async def initiative_design_check(job: dict, ctx: JobContext) -> None:
    """2026-10-29 phase 4: a finished UI step is run and looked at against the parent
    product's design system (initiatives/design_check.py)."""
    from initiatives.design_check import run_job  # noqa: PLC0415
    with _project_cost(job, ctx, "design_check"):   # its own line on the project cost
        return await run_job(job, ctx)


@register("initiative.ops_pr_check")
async def initiative_ops_pr_check(job: dict, ctx: JobContext) -> None:
    """2026-10-29 phase 6 / 21: a Squad-team PR outside the step pipeline gets the
    goal run + design check before the owner is handed it (initiatives/ops_pr.py)."""
    from initiatives.ops_pr import run_job  # noqa: PLC0415
    with _project_cost(job, ctx, "ops_pr"):
        return await run_job(job, ctx)


@register("initiative.discovery")
async def initiative_discovery(job: dict, ctx: JobContext) -> None:
    """2026-10-31: one step of a project's Discovery stage — intent, market research,
    what exists, the Product Brief (initiatives/discovery_flow.py)."""
    from initiatives.discovery_flow import run_job  # noqa: PLC0415
    with _project_cost(job, ctx, "discovery"):
        return await run_job(job, ctx)


@register("initiative.plan")
async def initiative_plan(job: dict, ctx: JobContext) -> None:
    """Projects Phase 3a: draft the Feature ▸ Milestone plan and
    ask the A to approve it (initiatives/gates.py)."""
    from initiatives.gates import run_plan_job  # noqa: PLC0415
    with _project_cost(job, ctx, "plan"):
        return await run_plan_job(job, ctx)


@register("initiative.tick")
async def initiative_tick(job: dict, ctx: JobContext) -> None:
    """Projects Phase 3c: one execution tick of a project —
    check-in gate, dispatch,
    merge watch, milestone done (initiatives/execution.py). Self-rescheduling."""
    from initiatives.execution import run  # noqa: PLC0415
    with _project_cost(job, ctx, "execution"):
        return await run(job, ctx)


@register("initiative.progress")
async def initiative_progress(job: dict, ctx: JobContext) -> None:
    """Project progress updates (initiatives/progress.py): flush the batched
    started / PR / CI / merged / blocked lines to the A (+ C / I)."""
    from initiatives.progress import run  # noqa: PLC0415
    return await run(job, ctx)


@register("initiative.merge_notify")
async def initiative_merge_notify(job: dict, ctx: JobContext) -> None:
    """One merged project PR (initiatives/merge_sync JOB_NOTIFY): the owner's
    "✅ Merged" line + the PR card edited to merged, within seconds. Raises
    (→ retry with backoff, then dead-letter = Ops Attention) when undelivered."""
    from initiatives.progress import run_merge_notify  # noqa: PLC0415
    return await run_merge_notify(job, ctx)


@register("initiative.merge_sweep")
async def initiative_merge_sweep(job: dict, ctx: JobContext) -> None:
    """After a worker (re)start: poll every live project's open PRs once — a
    merge whose webhook was lost during the deploy is announced in seconds,
    not at the next 5-minute tick (initiatives/merge_sync.sweep)."""
    from initiatives.merge_sync import run_sweep  # noqa: PLC0415
    return await run_sweep(job, ctx)


@register("initiative.attach_check")
async def initiative_attach_check(job: dict, ctx: JobContext) -> None:
    """Projects Phase 3d: does a new spec belong to a project
    goal? Jev suggests (shadow), the A attaches (initiatives/attach.py)."""
    from initiatives.attach import run  # noqa: PLC0415
    with _project_cost(job, ctx, "attach"):
        return await run(job, ctx)


@register("initiative.repo_wait")
async def initiative_repo_wait(job: dict, ctx: JobContext) -> None:
    """Projects Phase 5: a NEW project waits for the
    empty repo the customer creates — card once, then look for it through the
    tenant's App installation until found (initiatives/greenfield.py)."""
    from initiatives.greenfield import run  # noqa: PLC0415
    with _project_cost(job, ctx, "greenfield"):
        return await run(job, ctx)


@register("initiative.stale_check")
async def initiative_stale_check(job: dict, ctx: JobContext) -> None:
    """Projects Phase 3e: decisions whose code went stale or
    was changed elsewhere → ask the A (initiatives/memory.py)."""
    from initiatives.memory import run_stale_job  # noqa: PLC0415
    with _project_cost(job, ctx, "memory"):
        return await run_stale_job(job, ctx)


@register("spec_gen")
async def spec_gen(job: dict, ctx: JobContext) -> None:
    if (job.get("mode") or dq.MODE_EXEC) == dq.MODE_SHADOW:
        return await _observe(job, ctx)
    raise PermanentJobError("spec_gen exec runs on arq (run_spec_gen); durable row is shadow-only")

