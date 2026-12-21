"""
audit/logger.py — Full audit log for every operation in Squad. PostgreSQL-backed.
"""
from datetime import datetime, timedelta, timezone

from psycopg2.extras import Json

import db

# ── Write ──────────────────────────────────────────────────────────────

def log(
    action: str,
    project_id: str  = "",
    actor: str       = "system",
    actor_name: str  = "",
    target: str      = "",
    details: dict    = None,
    channel: str     = "web",
    status: str      = "success",
):
    try:
        with db.get_cursor() as cur:
            cur.execute("""
                INSERT INTO audit_log
                    (timestamp, project_id, actor, actor_name, action, target, details, channel, status)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
            """, (
                datetime.now(timezone.utc),
                project_id or "",
                actor or "system",
                actor_name or "",
                action,
                target or "",
                Json(details or {}),
                channel or "web",
                status or "success",
            ))
    except Exception as e:
        print(f"[audit] log error (non-blocking): {e}")


# ── Read ───────────────────────────────────────────────────────────────

def query(
    project_id: str  = None,
    actor: str       = None,
    action: str      = None,
    since_days: int  = 30,
    limit: int       = 100,
    offset: int      = 0,
) -> list[dict]:
    since = datetime.now(timezone.utc) - timedelta(days=since_days)
    conditions = ["timestamp >= %s"]
    params = [since]

    if project_id:
        conditions.append("project_id = %s")
        params.append(project_id)
    if actor:
        conditions.append("actor = %s")
        params.append(actor)
    if action:
        conditions.append("action = %s")
        params.append(action)

    where = " AND ".join(conditions)
    params += [limit, offset]

    with db.get_cursor() as cur:
        cur.execute(
            f"SELECT * FROM audit_log WHERE {where} ORDER BY timestamp DESC LIMIT %s OFFSET %s",
            params
        )
        result = []
        for r in cur.fetchall():
            d = dict(r)
            if isinstance(d.get("details"), str):
                import json
                try:
                    d["details"] = json.loads(d["details"])
                except Exception:
                    d["details"] = {}
            result.append(d)
        return result


def count(project_id: str = None, since_days: int = 30) -> dict:
    since = datetime.now(timezone.utc) - timedelta(days=since_days)
    params = [since]
    extra = ""
    if project_id:
        extra = " AND project_id=%s"
        params.append(project_id)

    with db.get_cursor() as cur:
        cur.execute(
            f"SELECT action, status, COUNT(*) FROM audit_log WHERE timestamp >= %s{extra} GROUP BY action, status",
            params
        )
        result = {}
        for row in cur.fetchall():
            action, status, cnt = row["action"], row["status"], row["count"]
            if action not in result:
                result[action] = {"success": 0, "failure": 0, "pending": 0}
            result[action][status] = result[action].get(status, 0) + cnt
        return result


def export_csv(project_id: str = None, since_days: int = 30) -> str:
    rows = query(project_id=project_id, since_days=since_days, limit=10000)
    if not rows:
        return "timestamp,project_id,actor,action,target,channel,status"
    headers = ["timestamp", "project_id", "actor", "actor_name", "action", "target", "channel", "status"]
    lines = [",".join(headers)]
    for r in rows:
        line = ",".join(
            f'"{str(r.get(h,"")).replace(chr(34), chr(39))}"'
            for h in headers
        )
        lines.append(line)
    return "\n".join(lines)


# ── Action constants ───────────────────────────────────────────────────

FIX_REQUESTED       = "fix_requested"
FIX_APPROVED        = "fix_approved"
FIX_REJECTED        = "fix_rejected"
FIX_EXECUTED        = "fix_executed"
FIX_FAILED          = "fix_failed"
PR_CREATED          = "pr_created"
PR_MERGED           = "pr_merged"
ROLLBACK            = "rollback"
WEBHOOK_RECEIVED    = "webhook_received"
INTEGRATION_ADDED   = "integration_added"
INTEGRATION_REMOVED = "integration_removed"
USER_MESSAGE        = "user_message"
ADMIN_COMMAND       = "admin_command"
PROACTIVE_FIX       = "proactive_fix"
SESSION_STARTED     = "session_started"

audit_log = log
