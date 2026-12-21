"""indexer/first_index.py — a newly registered project gets its first code index at once.

First live PR (2026-12-21): `POST /api/projects` enqueued nothing; the first index came 15 minutes later from the
stuck-project sweep (job_queue.worker.reindex_stuck_projects), so the request ran on an EMPTY ATLAS GRAPH. Now:
  * project create → kick(pid) in the background (FastAPI BackgroundTasks — the response is not delayed);
  * `first_run github-install` (the installation that makes repos clonable) → kick_unindexed() for every
    project with repos and no index yet.
The ARQ job is deduped per project (enqueue_indexing's _job_id), the stuck sweep stays the safety net (an index
that fails because GitHub is not connected yet is retried there). Never raises.
"""
from __future__ import annotations

from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squad.first_index")

_SQL_UNINDEXED = ("SELECT p.id FROM projects p WHERE COALESCE(p.repos::text, '{}') NOT IN ('{}', 'null', '') "
                  "AND NOT EXISTS (SELECT 1 FROM index_meta im WHERE im.project_id = p.id AND im.file_count > 0) "
                  "LIMIT 25")


def _project(pid: str) -> Optional[dict]:
    import db  # noqa: PLC0415
    return db.get_by_id("projects", pid)


async def kick(pid: str, *, get_project: Optional[Callable] = None, enqueue: Optional[Callable] = None) -> bool:
    """Enqueue the first index of one project (True = enqueued / already queued). Never raises."""
    try:
        proj = (get_project or _project)(pid) or {}
        if not proj or not proj.get("repos"):
            _log.info("first_index.skipped", project_id=str(pid)[:16], why="no_repos" if proj else "no_project")
            return False
        if enqueue is None:
            from job_queue.enqueue import enqueue_indexing as enqueue  # noqa: PLC0415
        project_dict = {"id": pid, "tenant_id": proj.get("tenant_id"),
                        "workspace_id": proj.get("workspace_id") or "default",
                        "name": proj.get("name") or pid, "repos": proj.get("repos") or {}}
        await enqueue(pid, project_dict, [], force_full=False)
        _log.info("first_index.enqueued", project_id=str(pid)[:16])
        return True
    except Exception as e:  # noqa: BLE001 — the stuck-project sweep retries it
        _log.warning("first_index.enqueue_failed", project_id=str(pid)[:16], error=type(e).__name__)
        return False


async def kick_unindexed(*, fetch_rows: Optional[Callable] = None, **kw: Any) -> int:
    """Every project with repos and no index yet → kick. Returns how many were enqueued. Never raises."""
    try:
        if fetch_rows is None:
            import db  # noqa: PLC0415

            def fetch_rows():
                return db.fetch_all(_SQL_UNINDEXED) or []
        n = 0
        for r in fetch_rows():
            n += bool(await kick(str(r.get("id") or ""), **kw))
        return n
    except Exception as e:  # noqa: BLE001
        _log.warning("first_index.kick_unindexed_failed", error=type(e).__name__)
        return 0


__all__ = ["kick", "kick_unindexed"]
