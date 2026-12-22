"""job_queue/project_guard.py — an indexing job never runs for a project that was deleted meanwhile (pytest #14853
trial run 2: a queued retry / the reindex_stuck sweep re-indexed a deleted project for 6 min)."""
from __future__ import annotations

from observability.logging import get_logger

_log = get_logger("squadcode.project_guard")


def project_gone(project_id: str) -> bool:
    """True only when the DB answered and the project row no longer exists (a queued / retried indexing job of a
    project deleted meanwhile — pytest #14853 run 2 re-indexed a deleted project for 6 min). Never raises; any DB
    problem = False (index as before)."""
    try:
        import db as _gdb  # noqa: PLC0415
        with _gdb.get_cursor() as cur:
            cur.execute("SELECT 1 FROM projects WHERE id = %s", (project_id,))
            gone = cur.fetchone() is None
    except Exception as e:  # noqa: BLE001
        _log.warning("project_guard.lookup_failed", project_id=str(project_id)[:24], error=type(e).__name__)
        return False
    if gone:
        _log.info("project_guard.skipped_deleted", project_id=str(project_id)[:24])
    return gone


__all__ = ["project_gone"]
