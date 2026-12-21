"""index_events.py — append-only event log for project indexing.

Per-step diagnostic trail so operators can answer "where did this re-index
get stuck?" without grepping container logs. Every meaningful step in
scanner.py / local_repo.py / routers/indexing.py writes one row.

The emit function never raises — index instrumentation must NEVER take
down the indexing job itself. DB outage during a write is logged and
swallowed.
"""
from __future__ import annotations

import json
import os
import time
from typing import Any, Iterable

import db

_RETENTION_DAYS = int(os.getenv("SQ_INDEX_EVENTS_RETENTION_DAYS", "7") or 7)
_MAX_DETAILS_BYTES = 32_000  # JSONB column stays sane


def _resolve_tenant_for_project(project_id: str) -> str | None:
    """Look up the project's tenant_id. Cached per-process? No — projects
    can move tenants (rare) and emit is called frequently but cheaply.
    Returns None on miss; the emit then writes tenant_id=NULL which is
    legal Phase A but will fail under Phase B RLS.
    """
    try:
        row = db.get_project(project_id) or {}
        tid = (row.get("tenant_id") or "").strip()
        return tid or None
    except Exception:
        return None


def emit(
    project_id: str,
    phase: str,
    *,
    repo_name: str | None = None,
    message: str | None = None,
    details: dict | None = None,
    level: str = "info",
    error: str | None = None,
) -> None:
    """Write one event row. Safe to call from any thread/async context.

    2026-05-11 isolation: every row now carries tenant_id (resolved from
    the project's row). Phase A — column nullable; Phase B will enforce
    RLS.

    Args:
        project_id: required — events without a project are not useful.
        phase: short dotted identifier (`clone.start`, `walk.complete`).
        repo_name: per-repo events fill this; project-level events leave
            it None.
        message: human-readable line shown verbatim in the live tail.
        details: small JSON blob (dropped if > 32KB after serialization).
        level: one of "info", "warn", "error".
        error: error text. Setting this auto-promotes level to "error".
    """
    if not project_id or not phase:
        return
    if error and level == "info":
        level = "error"
    _details_text = None
    if details is not None:
        try:
            _details_text = json.dumps(details, default=str)
            if len(_details_text) > _MAX_DETAILS_BYTES:
                _details_text = json.dumps({"_truncated": True, "size": len(_details_text)})
        except Exception:
            _details_text = None
    tenant_id = _resolve_tenant_for_project(project_id)
    try:
        with db.get_cursor() as cur:
            cur.execute(
                """
                INSERT INTO index_events (tenant_id, project_id, repo_name, phase, level, message, details, error)
                VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s)
                """,
                (
                    tenant_id,
                    project_id,
                    repo_name,
                    phase[:80],
                    level[:16],
                    (message or "")[:1000],
                    _details_text,
                    (error or None) and error[:2000],
                ),
            )
    except Exception as e:
        # Diagnostic-only — never break the caller.
        print(f"[index_events] emit failed ({phase}): {e}", flush=True)


def list_events(
    project_id: str,
    *,
    since_id: int | None = None,
    repo_name: str | None = None,
    limit: int = 200,
) -> list[dict]:
    """Fetch events for the live-tail UI. `since_id` lets the client
    poll incrementally — pass the highest id seen on the previous tick
    to get only new rows. Returns oldest-first so the UI can append.

    db.get_cursor() uses RealDictCursor, so fetchall() already returns
    plain dicts keyed by column name. Pre-2026-05-11 hotfix: an earlier
    `dict(zip(cols, r))` here zipped column names with the dict's keys
    (Python iterates dict keys), producing rows like
    {"phase": "phase", "message": "message", ...} — the frontend
    rendered the literal field names as cell content. Now we just cast
    each row dict to plain dict to be explicit.
    """
    limit = max(1, min(int(limit or 200), 500))
    try:
        with db.get_cursor() as cur:
            sql = [
                "SELECT id, project_id, repo_name, phase, level, message, details, error,",
                "       to_char(ts AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"') AS ts",
                "FROM index_events WHERE project_id = %s",
            ]
            args: list[Any] = [project_id]
            if since_id is not None:
                sql.append("AND id > %s")
                args.append(int(since_id))
            if repo_name:
                sql.append("AND repo_name = %s")
                args.append(repo_name)
            sql.append("ORDER BY id ASC LIMIT %s")
            args.append(limit)
            cur.execute("\n".join(sql), tuple(args))
            return [dict(row) for row in cur.fetchall()]
    except Exception as e:
        print(f"[index_events] list failed: {e}", flush=True)
        return []


def prune_older_than_days(days: int | None = None) -> int:
    """Retention sweep. Returns rows deleted. Safe to call from cron."""
    d = int(days if days is not None else _RETENTION_DAYS)
    try:
        with db.get_cursor() as cur:
            cur.execute(
                "DELETE FROM index_events WHERE ts < NOW() - (%s || ' days')::INTERVAL",
                (str(d),),
            )
            return cur.rowcount or 0
    except Exception as e:
        print(f"[index_events] prune failed: {e}", flush=True)
        return 0


__all__: Iterable[str] = ("emit", "list_events", "prune_older_than_days")
