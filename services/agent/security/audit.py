"""security/audit.py — one audit_log writer that works on the LIVE schema.

Prod's audit_log still has the original columns (id, timestamp, project_id,
actor, actor_name, action, target, details, channel, status); db.log_audit
writes tenant_id / user_id / entity_* / data, which only exist on fresh
databases — on prod those inserts fail (that's why the Sessions-page kill of
10-29 08:04 left no trace). This writer uses only the original columns; the
tenant goes into details.tenant_id. Never raises.
"""
from __future__ import annotations

import json
from typing import Any, Optional

from observability.logging import get_logger

log = get_logger(__name__)


def record(action: str, *, tenant_id: str = "", actor: str = "system", actor_name: str = "",
           target: str = "", details: Optional[dict] = None, channel: str = "system",
           status: str = "success", project_id: str = "", cur=None) -> Optional[int]:
    """Insert one row; returns its id (None when it could not be written)."""
    from security.secret_redactor import redact_obj  # noqa: PLC0415
    d: dict[str, Any] = dict(details or {})
    if tenant_id:
        d.setdefault("tenant_id", tenant_id)
    sql = ("INSERT INTO audit_log (project_id, actor, actor_name, action, target, details, "
           "channel, status) VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s, %s) RETURNING id")
    params = (str(project_id or "")[:200], str(actor or "system")[:200],
              str(actor_name or actor or "")[:200], str(action)[:120], str(target or "")[:300],
              json.dumps(redact_obj(d), ensure_ascii=False, default=str), str(channel or "")[:40],
              str(status or "success")[:40])
    try:
        if cur is not None:
            cur.execute(sql, params)
            row = cur.fetchone()
        else:
            import db  # noqa: PLC0415
            row = db.fetch_one(sql, params)
        rid = (row or {}).get("id") if isinstance(row, dict) else (row[0] if row else None)
        return int(rid) if rid is not None else None
    except Exception as e:  # noqa: BLE001 — audit is best-effort, but loud
        if cur is not None:
            raise
        log.warning("audit_record_failed", action=action, error=str(e)[:200])
        return None


def find(action: str, *, target: str = "", since_hours: int = 72, limit: int = 50) -> list:
    """Recent rows of one action (optionally one target), newest first."""
    import db  # noqa: PLC0415
    try:
        if target:
            return db.fetch_all(
                "SELECT id, timestamp, project_id, actor, actor_name, action, target, details, channel, "
                "status "
                "FROM audit_log WHERE action = %s AND target = %s AND timestamp > now() - "
                "make_interval(hours => %s) ORDER BY id DESC LIMIT %s",
                (action, target, int(since_hours), int(limit)))
        return db.fetch_all(
            "SELECT id, timestamp, project_id, actor, actor_name, action, target, details, channel, "
                "status "
            "FROM audit_log WHERE action = %s AND timestamp > now() - make_interval(hours => %s) "
            "ORDER BY id DESC LIMIT %s", (action, int(since_hours), int(limit)))
    except Exception as e:  # noqa: BLE001
        log.warning("audit_find_failed", action=action, error=str(e)[:200])
        return []
