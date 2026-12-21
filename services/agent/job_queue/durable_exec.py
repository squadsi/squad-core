"""job_queue/durable_exec.py — EXEC handlers (phase 2, durable-queue on):
the spec pipeline runs in the WORKER as a durable job.

Checkpoint = per todo. The authoritative progress is the pipeline's own
persisted state (v2_sessions.data.todo_pipeline_v2: todo_idx /
completed_todos); a background mirror copies it into the job checkpoint.

Resume (the job was released by a drain, or re-claimed after its lease
expired): the previous owner is fenced off by the lease, so it is safe to
  1. clear a FOREIGN session kickoff lock (else the 047 lock dup-suppresses us
     for up to 600s),
  2. reset this spec's milestones still claimed by a foreign container back
     to 'planning' (same rule the recovery agent's stranded scan applies),
then re-kick at the first incomplete todo — completed todos are never re-run.
"""
from __future__ import annotations

import asyncio
import json

from job_queue import durable as dq
from job_queue.durable_hooks import _v2_data
from job_queue.durable_runner import JobContext, PermanentJobError
from session_guard import SESSION_TERMINAL_STATES

_logger = dq._logger


def _load(sid: str, spec_id: str | None) -> tuple[dict, dict]:
    import db  # noqa: PLC0415
    from v2.spec import get_spec  # noqa: PLC0415
    sess = db.get_v2_session_by_id(sid)
    if not sess:
        raise PermanentJobError(f"session {sid[:12]} missing")
    raw = sess.get("data")
    data = json.loads(raw) if isinstance(raw, str) and raw else (raw or {})
    spec_id = spec_id or _v2_data(sess).get("spec_id") or data.get("spec_id")
    spec = get_spec(spec_id) if spec_id else None
    if not spec:
        raise PermanentJobError(f"spec {spec_id} missing for session {sid[:12]}")
    return sess, spec


def resume_idx(sess: dict, payload_idx: int, resumed: bool) -> int:
    """Fresh run → exactly the requested todo. Resume → the pipeline's own
    persisted todo_idx when it moved past the request (auto-advance), so
    completed todos are never re-executed."""
    cur = _v2_data(sess).get("todo_idx")
    if resumed and isinstance(cur, int) and cur >= payload_idx:
        return cur
    return payload_idx


def approved_todos(spec_id: str, wanted: list) -> list[dict]:
    """The approved todo rows, in the approval's order."""
    from v2.spec import list_todos_for_spec  # noqa: PLC0415
    by_id = {t.get("id"): t for t in list_todos_for_spec(spec_id) or []}
    return [by_id[i] for i in wanted if i in by_id]


def release_foreign_claims(sid: str, spec_id: str) -> dict:
    import db  # noqa: PLC0415
    from v2.heartbeat import container_fingerprint  # noqa: PLC0415
    fp = container_fingerprint()
    with db.get_cursor() as cur:
        cur.execute(
            "UPDATE v2_sessions SET kickoff_lock = NULL, kickoff_locked_at = NULL "
            "WHERE id = %s AND kickoff_lock IS NOT NULL AND kickoff_lock <> %s",
            (sid, fp),
        )
        kick = cur.rowcount or 0
        cur.execute(
            "UPDATE milestones m SET status = 'planning', claim_fingerprint = NULL "
            "FROM todos t WHERE t.id = m.todo_id AND t.spec_id = %s "
            "AND m.status IN ('planning', 'executing') "
            "AND m.claim_fingerprint IS NOT NULL AND m.claim_fingerprint <> %s",
            (spec_id, fp),
        )
        ms = cur.rowcount or 0
    return {"kickoff_lock": kick, "milestones": ms}


async def _mirror(ctx: JobContext, sid: str) -> None:
    """Copy the pipeline's per-todo progress into the job checkpoint."""
    import db  # noqa: PLC0415
    while True:
        await asyncio.sleep(dq.heartbeat_s())
        sess = await asyncio.to_thread(db.get_v2_session_by_id, sid)
        v2 = _v2_data(sess or {})
        cp = {**ctx.checkpoint, "todo_idx": v2.get("todo_idx"),
              "completed": len(v2.get("completed_todos") or []),
              "state": (sess or {}).get("state")}
        if cp != ctx.checkpoint:
            await ctx.save(cp)


async def _kick(ctx: JobContext, sess: dict, spec: dict, idx: int, feedback: str) -> None:
    from shared import wa_send  # noqa: PLC0415
    from v2.orchestration.spec_pipeline_v2 import _kickoff_todo_v2  # noqa: PLC0415
    if ctx.resumed:
        rel = await asyncio.to_thread(release_foreign_claims, sess["id"], spec["id"])
        _logger.info(f"[durable] resume sid={sess['id'][:12]} idx={idx} released={rel}")
        feedback = ""
    await ctx.save({**ctx.checkpoint, "started": True, "idx": idx, "resumed": ctx.resumed})
    mirror = asyncio.create_task(_mirror(ctx, sess["id"]))
    try:
        await _kickoff_todo_v2(session=sess, spec=spec, idx=idx, feedback=feedback,
                               wa_send=wa_send)
    finally:
        mirror.cancel()


async def run_spec_todo(job: dict, ctx: JobContext) -> None:
    p = ctx.payload
    sess, spec = await asyncio.to_thread(_load, p.get("sid") or "", p.get("spec_id"))
    if (sess.get("state") or "") in SESSION_TERMINAL_STATES:
        _logger.info(f"[durable] spec.todo skip: session {sess['id'][:12]} is {sess.get('state')}")
        return
    idx = resume_idx(sess, int(p.get("idx") or 0), ctx.resumed)
    await _kick(ctx, sess, spec, idx, p.get("feedback") or "")


async def run_spec_pipeline(job: dict, ctx: JobContext) -> None:
    from shared import wa_send  # noqa: PLC0415
    from v2.orchestration.spec_pipeline_v2 import run_per_todo_pipeline_serial_v2  # noqa: PLC0415
    p = ctx.payload
    sess, spec = await asyncio.to_thread(_load, p.get("sid") or "", p.get("spec_id"))
    if (sess.get("state") or "") in SESSION_TERMINAL_STATES:
        _logger.info(f"[durable] spec.pipeline skip: session {sess['id'][:12]} is {sess.get('state')}")
        return
    if _v2_data(sess).get("todo_ids"):
        # Pipeline state already initialised (this is a resume, or a duplicate
        # approval): never re-run intro/preflight — resume at the first
        # incomplete todo. Not initialised yet → (re)run the entry below.
        idx = int(_v2_data(sess).get("todo_idx") or 0)
        return await _kick(ctx, sess, spec, idx, "")
    approved = await asyncio.to_thread(approved_todos, spec["id"],
                                       list(p.get("approved_todo_ids") or []))
    await ctx.save({"started": True, "approved": len(approved)})
    mirror = asyncio.create_task(_mirror(ctx, sess["id"]))
    try:
        await run_per_todo_pipeline_serial_v2(session=sess, spec=spec,
                                              approved_todos=approved, wa_send=wa_send)
    finally:
        mirror.cancel()


async def run_spec_finalize(job: dict, ctx: JobContext) -> None:
    """Finalize (push + PR + summary) in the worker. Re-entrant by design
    (finalize lock + DB ground-truth guard): a resume just re-enters it."""
    import db  # noqa: PLC0415
    from shared import wa_send  # noqa: PLC0415
    from v2.orchestration.spec_pipeline_v2 import _finalize_per_todo_pipeline_v2  # noqa: PLC0415
    sid = ctx.payload.get("sid") or ""
    sess = await asyncio.to_thread(db.get_v2_session_by_id, sid)
    if not sess:
        raise PermanentJobError(f"session {sid[:12]} missing")
    if (sess.get("state") or "") in SESSION_TERMINAL_STATES:
        _logger.info(f"[durable] spec.finalize skip: session {sid[:12]} is {sess.get('state')}")
        return
    await ctx.save({**ctx.checkpoint, "started": True, "resumed": ctx.resumed})
    await _finalize_per_todo_pipeline_v2(session=sess, wa_send=wa_send)
