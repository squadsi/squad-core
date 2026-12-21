"""
task_queue.py — Persistent task queue using PostgreSQL.

Every task is saved here before it starts.
On server restart, any task that was "running" returns to "interrupted" state
and the user gets an immediate notification.
"""
import datetime
from datetime import timezone

import db


def save_task(task_id: str, phone: str, project_id: str, project_name: str,
              task_text: str, lang: str = "en", channel: str = "web",
              chat_id: str = None) -> None:
    with db.get_cursor() as cur:
        cur.execute("""
            INSERT INTO agent_tasks
                (id, phone, project_id, project_name, task_text, lang, channel, chat_id, status, created_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'pending',%s)
            ON CONFLICT (id) DO UPDATE SET status='pending'
        """, (task_id, phone, project_id, project_name, task_text, lang, channel,
              chat_id or phone, datetime.datetime.now(timezone.utc)))


def mark_running(task_id: str) -> None:
    with db.get_cursor() as cur:
        cur.execute("UPDATE agent_tasks SET status='running', started_at=%s WHERE id=%s",
                    (datetime.datetime.now(timezone.utc), task_id))


def mark_done(task_id: str) -> None:
    with db.get_cursor() as cur:
        cur.execute("UPDATE agent_tasks SET status='done', finished_at=%s WHERE id=%s",
                    (datetime.datetime.now(timezone.utc), task_id))


def mark_failed(task_id: str, error: str = "") -> None:
    with db.get_cursor() as cur:
        cur.execute("UPDATE agent_tasks SET status='failed', finished_at=%s, error=%s WHERE id=%s",
                    (datetime.datetime.now(timezone.utc), error[:500], task_id))


def get_interrupted() -> list[dict]:
    try:
        with db.get_cursor() as cur:
            cur.execute("SELECT * FROM agent_tasks WHERE status='running'")
            return [dict(r) for r in cur.fetchall()]
    except Exception:
        return []


def mark_interrupted(task_id: str) -> None:
    with db.get_cursor() as cur:
        cur.execute("UPDATE agent_tasks SET status='interrupted' WHERE id=%s", (task_id,))


def get_task(task_id: str) -> dict | None:
    """Returns the full task record for a given task_id, or None if not found."""
    try:
        with db.get_cursor() as cur:
            cur.execute("SELECT * FROM agent_tasks WHERE id=%s", (task_id,))
            row = cur.fetchone()
            return dict(row) if row else None
    except Exception:
        return None


# kept for callers that used the old init_db() call
def init_db():
    pass
