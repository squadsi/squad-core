"""job_queue/brain_sweeps.py — keep the code brain in step with the branches (2026-10-29).

`atlas_drift_sweep` (every 15 min): for every indexed repo, ls-remote the branch
the index tracks and compare with index_meta.last_indexed_sha. Behind → enqueue
the delta re-index. This is what makes "every merged PR is re-indexed" true even
when the merge webhook's enqueue was deduped against a job already running
(it cloned BEFORE the merge), the job died in a deploy restart, or the push was
straight to the branch. The snapshot (head vs indexed, behind since) is kept in
Redis for the Ops brain probe.

`graph_sweep` (every 10 min): rebuild the stored code graph of ONE repo whose
graph SHA differs from its indexed SHA (the post-index build was skipped: busy,
low memory, worker restart).
"""
from __future__ import annotations

import asyncio
import json
import os
import time

from observability.logging import get_logger

_log = get_logger("squadcode.brain_sweeps")
DRIFT_KEY = "brain:atlas:drift"


def _redis():
    try:
        from atlas.tools import _get_redis  # noqa: PLC0415 — the shared client
        return _get_redis()
    except Exception as e:  # noqa: BLE001
        _log.debug("brain_redis_unavailable", error=type(e).__name__)
        return None


def load_drift() -> dict:
    """Last drift snapshot {checked_at, repos:{pid/alias:{...}}} or {}."""
    r = _redis()
    if r is None:
        return {}
    try:
        raw = r.get(DRIFT_KEY)
        return json.loads(raw) if raw else {}
    except Exception as e:  # noqa: BLE001
        _log.debug("brain_drift_load_failed", error=type(e).__name__)
        return {}


def _index_rows() -> list[dict]:
    import db  # noqa: PLC0415
    with db.get_cursor() as cur:
        cur.execute(
            "SELECT p.id AS project_id, p.tenant_id, p.name, p.repos, m.repo_name, m.full_repo, "
            "m.last_indexed_sha, m.last_indexed_branch, m.indexed_at "
            "FROM projects p JOIN index_meta m ON m.project_id = p.id")
        return [dict(r) for r in (cur.fetchall() or [])]


def _drift_go(bg_guard, pid: str, tid: str, heads: list, rds, budgets: dict) -> tuple[bool, str]:
    """Re-index a behind project now? breaker / tenant budget first, then the per-SHA memo:
    the same HEAD SHA that already failed waits for its back-off (loopfix 2026-11-10)."""
    if tid not in budgets:
        budgets[tid] = bg_guard.budget_check(tid)
    ok, why = bg_guard.background_index_allowed(pid, tid, budget=budgets[tid], heads=heads)
    if not ok:
        return False, why
    if not bg_guard.allowed("index", pid):   # breaker open: only the never-tried HEAD SHAs get their one try
        heads = [(repo, head) for repo, head in heads if bg_guard.new_sha_while_open(pid, [(repo, head)])]
    decisions = [bg_guard.drift_decide(pid, repo, head, redis=rds) for repo, head in heads]
    return any(d[0] for d in decisions), ",".join(sorted({d[1] for d in decisions}))


async def atlas_drift_sweep(ctx=None) -> dict:
    from job_queue.cron_lock import try_acquire_cron_lock  # noqa: PLC0415
    if not try_acquire_cron_lock("atlas_drift_sweep", ttl_seconds=600):
        return {"skipped": "leader_lock"}
    from identity.github_token import require_github_token  # noqa: PLC0415
    from v2.atlas_freshness import _extract_full_repo, _ls_remote_head_sha  # noqa: PLC0415
    prev = (load_drift() or {}).get("repos") or {}
    rows = await asyncio.to_thread(_index_rows)
    toks: dict = {}
    snap: dict = {}
    behind_projects: dict = {}
    sem = asyncio.Semaphore(4)

    async def _one(r: dict) -> None:
        tid = r.get("tenant_id") or ""
        if tid not in toks:
            try:
                toks[tid] = await asyncio.to_thread(require_github_token, tid)
            except Exception as e:  # noqa: BLE001
                _log.warning("atlas_drift_no_token", tenant=tid[:14], error=type(e).__name__)
                toks[tid] = ""
        tok = toks[tid]
        full = r.get("full_repo") or _extract_full_repo((r.get("repos") or {}).get(r["repo_name"]))
        key = f"{r['project_id']}/{r['repo_name']}"
        head = ""
        if tok and full:
            async with sem:
                head = await _ls_remote_head_sha(full, tok, r.get("last_indexed_branch") or "HEAD")
        idx = r.get("last_indexed_sha") or ""
        behind = bool(head and idx and head != idx)
        since = (prev.get(key) or {}).get("behind_since") if behind else None
        snap[key] = {"tenant_id": tid, "project": r.get("name"), "repo": r["repo_name"],
                     "branch": r.get("last_indexed_branch"), "head": head[:12], "indexed": idx[:12],
                     "behind": behind, "behind_since": since or (time.time() if behind else None),
                     "indexed_at": str(r.get("indexed_at") or "")[:19], "checked": bool(head)}
        if behind:
            behind_projects.setdefault(r["project_id"], []).append((r["repo_name"], head))

    await asyncio.gather(*[_one(r) for r in rows])
    from job_queue import bg_guard  # noqa: PLC0415 — failed-SHA memo + breaker + budget (loopfix)
    for key, v in snap.items():
        if v["checked"] and not v["behind"]:
            await asyncio.to_thread(bg_guard.drift_caught_up, *key.split("/", 1))
    enq, held = 0, {}
    if behind_projects:
        from identity.resolver import load_json  # noqa: PLC0415
        from job_queue.enqueue import enqueue_indexing  # noqa: PLC0415
        projects = load_json("projects") or {}
        rds, budgets = _redis(), {}
        for pid, heads in behind_projects.items():
            proj = projects.get(pid)
            if not proj:
                continue
            go, why = await asyncio.to_thread(_drift_go, bg_guard, pid, proj.get("tenant_id") or "", heads,
                                              rds, budgets)
            if not go:
                held[pid[:16]] = why
                continue
            try:
                await enqueue_indexing(pid, proj, list(proj.get("admins") or []) or ["atlas-drift"], force_full=False)
                enq += 1
            except Exception as e:  # noqa: BLE001
                _log.warning("atlas_drift_enqueue_failed", project=pid[:14], error=type(e).__name__)
    out = {"checked_at": time.time(), "repos": snap, "behind": len([v for v in snap.values() if v["behind"]]),
           "enqueued": enq, "held": held, "unchecked": len([v for v in snap.values() if not v["checked"]])}
    r = _redis()
    if r is not None:
        try:
            r.set(DRIFT_KEY, json.dumps(out), ex=6 * 3600)
        except Exception as e:  # noqa: BLE001
            _log.debug("brain_drift_store_failed", error=type(e).__name__)
    _log.info("atlas_drift_sweep", repos=len(snap), behind=out["behind"], enqueued=enq, held=held,
              unchecked=out["unchecked"])
    return {k: v for k, v in out.items() if k != "repos"}


def _graph_candidates() -> list[dict]:
    from v2 import graph_store  # noqa: PLC0415
    out = []
    for r in _index_rows():
        sha = r.get("last_indexed_sha") or ""
        if sha and graph_store.stored_sha(r["project_id"], r["repo_name"]) != sha                 and graph_store.skipped_sha(r["project_id"], r["repo_name"])[0] != sha:
            out.append(r)
    return out


async def graph_sweep(ctx=None) -> dict:
    """Rebuild ONE stale stored graph (oldest index first). Never raises."""
    from job_queue.cron_lock import try_acquire_cron_lock  # noqa: PLC0415
    from v2 import graph_store  # noqa: PLC0415
    if not try_acquire_cron_lock("graph_sweep", ttl_seconds=540):
        return {"skipped": "leader_lock"}
    try:
        cands = await asyncio.to_thread(_graph_candidates)
        skip = set((os.getenv("SQ_GRAPH_SWEEP_SKIP", "") or "").split(","))
        for r in sorted(cands, key=lambda x: str(x.get("indexed_at") or "")):
            key = f"{r['project_id']}/{r['repo_name']}"
            if key in skip:
                continue
            from identity.resolver import load_json  # noqa: PLC0415
            from workspace.local_repo import get_manager  # noqa: PLC0415
            proj = (load_json("projects") or {}).get(r["project_id"]) or {}
            repos = proj.get("repos") or r.get("repos") or {}
            mgr = get_manager(r["project_id"], repos, "", tenant_id=r.get("tenant_id") or "")
            path = await asyncio.to_thread(mgr.ensure_repo, r["repo_name"])
            from v2.graphify_discovery import _repo_head_sha  # noqa: PLC0415
            head = await asyncio.to_thread(_repo_head_sha, str(path))
            if head and head != (r.get("last_indexed_sha") or ""):
                continue  # clone ahead of the index → the drift sweep re-indexes first
            res = await asyncio.to_thread(graph_store.build, r["project_id"], r["repo_name"], path,
                                          r.get("last_indexed_sha") or "", tenant_id=r.get("tenant_id") or "")
            _log.info("graph_sweep", repo=key, status=res.get("status"), stale=len(cands))
            if res.get("status") in ("built", "fresh", "failed"):
                return {"repo": key, **res, "stale": len(cands)}
            # too_big / low_mem / busy → try the next one only for too_big
            if res.get("status") != "too_big":
                return {"repo": key, **res, "stale": len(cands)}
        return {"stale": len(cands)}
    except Exception as e:  # noqa: BLE001
        _log.warning("graph_sweep_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
        return {"error": type(e).__name__}


def _design_candidates() -> list[dict]:
    from indexer import design_md  # noqa: PLC0415
    out = []
    for r in _index_rows():
        sha = (r.get("last_indexed_sha") or "")[:8]
        st = design_md.read_state(r["project_id"], r["repo_name"])
        if sha and (st.get("sha") or "")[:8] != sha:
            out.append(r)
    return out


async def design_md_sweep(ctx=None, limit: int = 4, budget_s: float = 300.0) -> dict:
    """DESIGN.md for repos whose last verdict is not at the indexed commit (2026-10-30):
    backend by the code index → marked without a clone; front → clone (worker sandbox,
    read-only) at the indexed commit → build + store. Never raises."""
    from indexer import design_md  # noqa: PLC0415
    if design_md.mode() == "off":
        return {"skipped": "disabled"}
    from job_queue.cron_lock import try_acquire_cron_lock  # noqa: PLC0415
    if not try_acquire_cron_lock("design_md_sweep", ttl_seconds=540):
        return {"skipped": "leader_lock"}
    out: dict = {"built": 0, "backend": 0, "skipped": 0, "failed": 0}
    try:
        cands = await asyncio.to_thread(_design_candidates)
        out["stale"] = len(cands)
        t0 = time.monotonic()
        from identity.resolver import load_json  # noqa: PLC0415
        projs = load_json("projects") or {}
        for r in sorted(cands, key=lambda x: str(x.get("indexed_at") or ""))[: max(1, int(limit))]:
            if time.monotonic() - t0 > budget_s:
                break
            pid, repo, sha = r["project_id"], r["repo_name"], r.get("last_indexed_sha") or ""
            if await asyncio.to_thread(design_md.backend_by_index, pid) is True:
                design_md.write_state(pid, repo, sha=sha, kind="backend", chars=0, by="index")
                out["backend"] += 1
                continue
            from workspace.local_repo import get_manager  # noqa: PLC0415
            proj = projs.get(pid) or {}
            try:
                mgr = get_manager(pid, proj.get("repos") or r.get("repos") or {}, "", tenant_id=r.get("tenant_id") or "")
                path = await asyncio.to_thread(mgr.ensure_repo, repo)
                from v2.graphify_discovery import _repo_head_sha  # noqa: PLC0415
                head = await asyncio.to_thread(_repo_head_sha, str(path))
            except Exception as e:  # noqa: BLE001 — one repo's clone failure never stops the sweep
                _log.warning("design_md_sweep_clone_failed", repo=f"{pid}/{repo}", error=type(e).__name__)
                design_md.write_state(pid, repo, sha=sha, kind="failed", error=f"clone:{type(e).__name__}")
                out["failed"] += 1
                continue
            if head and head != sha:
                out["skipped"] += 1   # clone ahead of the index → the index pass builds it at its commit
                continue
            res = await asyncio.to_thread(design_md.build_repo, pid, {**proj, "id": pid}, repo, path,
                                          tenant_id=r.get("tenant_id") or proj.get("tenant_id") or "",
                                          indexed_sha=sha)
            key = {"built": "built", "backend": "backend"}.get(res.get("status") or "", "failed")
            out[key] += 1
            _log.info("design_md_sweep", repo=f"{pid}/{repo}", status=res.get("status"), chars=res.get("chars"))
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("design_md_sweep_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
        return {**out, "error": type(e).__name__}


def crons(arq_cron) -> list:
    """The two sweeps for WorkerSettings.cron_jobs (kept here: worker.py is at its LOC cap)."""
    from cost.context import job_attributed  # noqa: PLC0415 — every cron runs in a cost scope
    return [arq_cron(job_attributed(atlas_drift_sweep, source="arq:atlas_drift_sweep"),
                     minute=set(range(4, 60, 15)), run_at_startup=False, unique=True),
            arq_cron(job_attributed(graph_sweep, source="arq:graph_sweep"),
                     minute=set(range(9, 60, 10)), run_at_startup=False, unique=True),
            arq_cron(job_attributed(design_md_sweep, source="arq:design_md_sweep"),
                     minute=set(range(2, 60, 10)), run_at_startup=False, unique=True),
            arq_cron(job_attributed(__import__("initiatives.pr_triage", fromlist=["_"]).sweep,
                                    source="arq:pr_triage_sweep"),   # stale Squad PRs, daily
                     hour={7}, minute={40}, run_at_startup=False, unique=True),
            arq_cron(job_attributed(__import__("initiatives.self_close", fromlist=["_"]).sweep,
                                    source="arq:self_close_sweep"),  # own false alarms, 10 min
                     minute=set(range(7, 60, 10)), run_at_startup=False, unique=True),
            arq_cron(job_attributed(__import__("job_queue.bg_guard", fromlist=["_"]).budget_sweep,
                                    source="arq:bg_budget_sweep"),   # tenant background budget, 15 min
                     minute=set(range(11, 60, 15)), run_at_startup=False, unique=True)]


__all__ = ["DRIFT_KEY", "atlas_drift_sweep", "crons", "design_md_sweep", "graph_sweep", "load_drift"]
