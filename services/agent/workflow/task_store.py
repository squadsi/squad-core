"""
task_store.py — PostgreSQL-backed task store with full trace

Schema:
  workflow_tasks  — one row per task, full JSON state
  workflow_traces — one row per transition/event, immutable log
"""
import uuid
from datetime import datetime, timezone
from typing import Optional

from psycopg2.extras import Json

import db

from .states import RiskLevel, State, TaskType


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def init_db():
    pass  # Schema managed in db.init_schema()


# ── Task CRUD ─────────────────────────────────────────────────────────

def create_task(
    phone: str,
    raw_request: str,
    project_id: str = "",
    repo_scope: list[str] = None,
    risk_level: RiskLevel = RiskLevel.MEDIUM,
    task_type: TaskType = TaskType.UNKNOWN,
) -> str:
    """Create new task, return task_id."""
    task_id = f"tsk_{uuid.uuid4().hex[:8]}"
    with db.get_cursor() as cur:
        cur.execute("""
            INSERT INTO workflow_tasks
                (task_id, phone, project_id, repo_scope, state,
                 risk_level, task_type, raw_request, data)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        """, (
            task_id, phone, project_id,
            Json(repo_scope or []),
            State.INTAKE.value,
            risk_level.value, task_type.value,
            raw_request, Json({}),
        ))
        cur.execute("""
            INSERT INTO workflow_traces
                (task_id, from_state, to_state, actor, action, reason, artifacts)
            VALUES (%s, NULL, %s, 'system', 'created', 'New task registered', %s)
        """, (task_id, State.INTAKE.value, Json({"raw_request": raw_request[:200]})))

    return task_id


def get_task(task_id: str) -> Optional[dict]:
    with db.get_cursor() as cur:
        cur.execute("SELECT * FROM workflow_tasks WHERE task_id=%s", (task_id,))
        row = cur.fetchone()
        return dict(row) if row else None


def get_active_task(phone: str) -> Optional[dict]:
    """Get the most recent non-closed task for a user."""
    with db.get_cursor() as cur:
        cur.execute("""
            SELECT * FROM workflow_tasks
            WHERE phone=%s AND state NOT IN ('closed')
            ORDER BY created_at DESC LIMIT 1
        """, (phone,))
        row = cur.fetchone()
        return dict(row) if row else None


def update_task_data(task_id: str, data_patch: dict):
    """Merge data_patch into task.data JSONB."""
    with db.get_cursor() as cur:
        cur.execute("SELECT data FROM workflow_tasks WHERE task_id=%s", (task_id,))
        row = cur.fetchone()
        if not row:
            return
        current = dict(row["data"]) if row["data"] else {}
        current.update(data_patch)
        cur.execute(
            "UPDATE workflow_tasks SET data=%s, updated_at=NOW() WHERE task_id=%s",
            (Json(current), task_id)
        )


# ── Transitions ───────────────────────────────────────────────────────

def transition(
    task_id: str,
    to_state: State,
    reason: str = "",
    artifacts: dict = None,
    actor: str = "system",
) -> bool:
    """
    Move task to new state. Validates transition.
    Returns True on success, False if invalid.
    """
    from .states import can_transition

    with db.get_cursor() as cur:
        cur.execute("SELECT state FROM workflow_tasks WHERE task_id=%s", (task_id,))
        row = cur.fetchone()
        if not row:
            return False

        from_state = State(row["state"])
        if not can_transition(from_state, to_state):
            print(f"[workflow] invalid transition {from_state} → {to_state} for {task_id}")
            return False

        cur.execute(
            "UPDATE workflow_tasks SET state=%s, block_info=NULL, updated_at=NOW() WHERE task_id=%s",
            (to_state.value, task_id)
        )
        cur.execute("""
            INSERT INTO workflow_traces
                (task_id, from_state, to_state, actor, action, reason, artifacts)
            VALUES (%s, %s, %s, %s, 'transition', %s, %s)
        """, (task_id, from_state.value, to_state.value, actor, reason, Json(artifacts or {})))

    print(f"[workflow] {task_id}: {from_state.value} → {to_state.value} ({reason[:60]})")
    return True


def block(
    task_id: str,
    reason: str,
    resume_from: State,
    required_action: str = "",
    artifacts: dict = None,
) -> bool:
    """Block task with explicit reason and resume point."""
    with db.get_cursor() as cur:
        cur.execute("SELECT state FROM workflow_tasks WHERE task_id=%s", (task_id,))
        row = cur.fetchone()
        if not row:
            return False

        from_state = State(row["state"])
        block_info = {
            "reason": reason,
            "blocking_state": from_state.value,
            "resume_from_state": resume_from.value,
            "required_action": required_action,
            "blocked_at": _now(),
        }
        cur.execute(
            "UPDATE workflow_tasks SET state=%s, block_info=%s, updated_at=NOW() WHERE task_id=%s",
            (State.BLOCKED.value, Json(block_info), task_id)
        )
        cur.execute("""
            INSERT INTO workflow_traces
                (task_id, from_state, to_state, actor, action, reason, artifacts)
            VALUES (%s, %s, %s, 'system', 'blocked', %s, %s)
        """, (
            task_id, from_state.value, State.BLOCKED.value, reason,
            Json({**(artifacts or {}), "resume_from": resume_from.value,
                  "required_action": required_action})
        ))

    print(f"[workflow] {task_id}: BLOCKED from {from_state.value} — {reason[:80]}")
    return True


def resume(task_id: str, reason: str = "User resumed", actor: str = "user") -> bool:
    """Resume a blocked task to its resume_from_state."""
    with db.get_cursor() as cur:
        cur.execute("SELECT state, block_info FROM workflow_tasks WHERE task_id=%s", (task_id,))
        row = cur.fetchone()
        if not row or row["state"] != State.BLOCKED.value:
            return False

        block_info = dict(row["block_info"]) if row["block_info"] else {}
        resume_state = State(block_info.get("resume_from_state", State.INTAKE.value))

        cur.execute(
            "UPDATE workflow_tasks SET state=%s, block_info=NULL, updated_at=NOW() WHERE task_id=%s",
            (resume_state.value, task_id)
        )
        cur.execute("""
            INSERT INTO workflow_traces
                (task_id, from_state, to_state, actor, action, reason, artifacts)
            VALUES (%s, %s, %s, %s, 'resumed', %s, %s)
        """, (task_id, State.BLOCKED.value, resume_state.value, actor, reason, Json({})))

    print(f"[workflow] {task_id}: RESUMED → {resume_state.value}")
    return True


def close_task(task_id: str, reason: str = "completed", actor: str = "system"):
    with db.get_cursor() as cur:
        cur.execute("SELECT state FROM workflow_tasks WHERE task_id=%s", (task_id,))
        row = cur.fetchone()
        if not row:
            return
        from_state = State(row["state"])
        cur.execute(
            "UPDATE workflow_tasks SET state=%s, updated_at=NOW() WHERE task_id=%s",
            (State.CLOSED.value, task_id)
        )
        cur.execute("""
            INSERT INTO workflow_traces
                (task_id, from_state, to_state, actor, action, reason, artifacts)
            VALUES (%s, %s, %s, %s, 'closed', %s, %s)
        """, (task_id, from_state.value, State.CLOSED.value, actor, reason, Json({})))


# ── Trace ─────────────────────────────────────────────────────────────

def get_trace(task_id: str) -> list[dict]:
    with db.get_cursor() as cur:
        cur.execute(
            "SELECT * FROM workflow_traces WHERE task_id=%s ORDER BY id ASC",
            (task_id,)
        )
        return [dict(r) for r in cur.fetchall()]


# ── Helpers ───────────────────────────────────────────────────────────

def format_block_msg(task: dict, lang: str = "en") -> str:
    block = task.get("block_info") or {}
    reason = block.get("reason", "Unknown reason")
    resume = block.get("resume_from_state", "")
    action = block.get("required_action", "")
    msg = f"⛔ *Blocked*\n\n*Reason:* {reason}"
    if action:
        msg += f"\n*Required:* {action}"
    if resume:
        msg += f"\n*Resumes from:* `{resume}`"
    return msg
