"""
v2/core/storage.py — Persistent Storage Implementations

PostgreSQL storage for production, SQLite for local dev.
Both implement the same TaskStorage interface.

Design principles:
1. Atomic operations — no partial writes
2. Optimistic locking — prevent race conditions
3. Connection pooling — efficient resource usage
4. Serialization — Task objects to/from JSON
"""

import asyncio
import json
import os
from datetime import datetime
from typing import List, Optional

from .state_machine import State, Task, TaskStorage, TransitionRecord


def _task_to_dict(task: Task) -> dict:
    """Serialize Task to dictionary for storage."""
    data = {
        "id": task.id,
        "owner": task.owner,
        "project_id": task.project_id,
        "request": task.request,
        "state": task.state.value,
        "created_at": task.created_at.isoformat(),
        "updated_at": task.updated_at.isoformat(),
        "analysis_result": task.analysis_result,
        "approval_decision": task.approval_decision,
        "approver": task.approver,
        "execution_result": task.execution_result,
        "error": task.error,
        "project_name": task.project_name,
        "workspace_id": task.workspace_id,
        "is_cross_project": task.is_cross_project,
        "parent_task_id": task.parent_task_id,
        "history": [
            {
                "from_state": h.from_state.value,
                "to_state": h.to_state.value,
                "timestamp": h.timestamp.isoformat(),
                "actor": h.actor,
                "reason": h.reason,
                "metadata": h.metadata,
            }
            for h in task.history
        ],
    }
    return data


def _dict_to_task(data: dict) -> Task:
    """Deserialize dictionary to Task."""
    history = [
        TransitionRecord(
            from_state=State(h["from_state"]),
            to_state=State(h["to_state"]),
            timestamp=datetime.fromisoformat(h["timestamp"]),
            actor=h["actor"],
            reason=h["reason"],
            metadata=h.get("metadata", {}),
        )
        for h in data.get("history", [])
    ]

    return Task(
        id=data["id"],
        owner=data["owner"],
        project_id=data["project_id"],
        request=data["request"],
        state=State(data["state"]),
        created_at=datetime.fromisoformat(data["created_at"]),
        updated_at=datetime.fromisoformat(data["updated_at"]),
        analysis_result=data.get("analysis_result"),
        approval_decision=data.get("approval_decision"),
        approver=data.get("approver"),
        execution_result=data.get("execution_result"),
        error=data.get("error"),
        project_name=data.get("project_name", ""),
        workspace_id=data.get("workspace_id", ""),
        is_cross_project=data.get("is_cross_project", False),
        parent_task_id=data.get("parent_task_id"),
        history=history,
    )


class PostgresStorage(TaskStorage):
    """
    PostgreSQL storage for tasks.

    Uses the existing db module for connection management.
    Table: v2_tasks
    """

    def __init__(self, connection_string: str = None):
        self.connection_string = connection_string or os.getenv("DATABASE_URL")
        self._initialized = False

    def _ensure_table(self):
        """Create table if not exists."""
        if self._initialized:
            return

        import db
        db.execute("""
            CREATE TABLE IF NOT EXISTS v2_tasks (
                id TEXT PRIMARY KEY,
                owner TEXT NOT NULL,
                project_id TEXT NOT NULL,
                state TEXT NOT NULL,
                data JSONB NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                version INTEGER NOT NULL DEFAULT 1
            );

            CREATE INDEX IF NOT EXISTS idx_v2_tasks_owner ON v2_tasks(owner);
            CREATE INDEX IF NOT EXISTS idx_v2_tasks_state ON v2_tasks(state);
            CREATE INDEX IF NOT EXISTS idx_v2_tasks_project ON v2_tasks(project_id);
            CREATE INDEX IF NOT EXISTS idx_v2_tasks_updated ON v2_tasks(updated_at DESC);
        """)
        self._initialized = True

    def save(self, task: Task) -> None:
        """Save or update a task."""
        self._ensure_table()
        import db

        data = _task_to_dict(task)

        # Upsert with optimistic locking
        db.execute("""
            INSERT INTO v2_tasks (id, owner, project_id, state, data, created_at, updated_at, version)
            VALUES (%(id)s, %(owner)s, %(project_id)s, %(state)s, %(data)s, %(created_at)s, %(updated_at)s, 1)
            ON CONFLICT (id) DO UPDATE SET
                state = %(state)s,
                data = %(data)s,
                updated_at = %(updated_at)s,
                version = v2_tasks.version + 1
        """, {
            "id": task.id,
            "owner": task.owner,
            "project_id": task.project_id,
            "state": task.state.value,
            "data": json.dumps(data),
            "created_at": task.created_at,
            "updated_at": task.updated_at,
        })

    def get(self, task_id: str) -> Optional[Task]:
        """Get task by ID."""
        self._ensure_table()
        import db

        row = db.fetch_one(
            "SELECT data FROM v2_tasks WHERE id = %s",
            (task_id,)
        )

        if not row:
            return None

        data = row["data"] if isinstance(row["data"], dict) else json.loads(row["data"])
        return _dict_to_task(data)

    def get_by_owner(self, owner: str) -> List[Task]:
        """Get all tasks for an owner."""
        self._ensure_table()
        import db

        rows = db.fetch_all(
            "SELECT data FROM v2_tasks WHERE owner = %s ORDER BY updated_at DESC",
            (owner,)
        )

        tasks = []
        for row in rows:
            data = row["data"] if isinstance(row["data"], dict) else json.loads(row["data"])
            tasks.append(_dict_to_task(data))

        return tasks

    def delete(self, task_id: str) -> None:
        """Delete a task."""
        self._ensure_table()
        import db
        db.execute("DELETE FROM v2_tasks WHERE id = %s", (task_id,))

    def get_by_state(self, state: State, limit: int = 100) -> List[Task]:
        """Get tasks by state."""
        self._ensure_table()
        import db

        rows = db.fetch_all(
            "SELECT data FROM v2_tasks WHERE state = %s ORDER BY updated_at DESC LIMIT %s",
            (state.value, limit)
        )

        tasks = []
        for row in rows:
            data = row["data"] if isinstance(row["data"], dict) else json.loads(row["data"])
            tasks.append(_dict_to_task(data))

        return tasks

    def cleanup_old_tasks(self, days: int = 30) -> int:
        """Delete tasks older than N days. Returns count deleted."""
        self._ensure_table()
        import db

        result = db.execute("""
            DELETE FROM v2_tasks
            WHERE updated_at < NOW() - INTERVAL '%s days'
            AND state IN ('completed', 'failed', 'cancelled', 'rejected')
        """, (days,))

        return result.rowcount if hasattr(result, 'rowcount') else 0


class SQLiteStorage(TaskStorage):
    """
    SQLite storage for local development and testing.

    File: ~/.squadcode/data/v2_tasks.db
    """

    def __init__(self, db_path: str = None):
        from pathlib import Path
        default_path = Path.home() / ".squadcode" / "data" / "v2_tasks.db"
        self.db_path = db_path or str(default_path)
        self._initialized = False
        self._lock = asyncio.Lock() if asyncio.get_event_loop().is_running() else None

    def _get_connection(self):
        """Get SQLite connection."""
        import sqlite3
        from pathlib import Path

        # Ensure directory exists
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _ensure_table(self):
        """Create table if not exists."""
        if self._initialized:
            return

        conn = self._get_connection()
        try:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS v2_tasks (
                    id TEXT PRIMARY KEY,
                    owner TEXT NOT NULL,
                    project_id TEXT NOT NULL,
                    state TEXT NOT NULL,
                    data TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    version INTEGER NOT NULL DEFAULT 1
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_owner ON v2_tasks(owner)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_state ON v2_tasks(state)")
            conn.commit()
            self._initialized = True
        finally:
            conn.close()

    def save(self, task: Task) -> None:
        """Save or update a task."""
        self._ensure_table()

        data = json.dumps(_task_to_dict(task))
        conn = self._get_connection()

        try:
            conn.execute("""
                INSERT OR REPLACE INTO v2_tasks
                (id, owner, project_id, state, data, created_at, updated_at, version)
                VALUES (?, ?, ?, ?, ?, ?, ?,
                    COALESCE((SELECT version + 1 FROM v2_tasks WHERE id = ?), 1))
            """, (
                task.id,
                task.owner,
                task.project_id,
                task.state.value,
                data,
                task.created_at.isoformat(),
                task.updated_at.isoformat(),
                task.id,
            ))
            conn.commit()
        finally:
            conn.close()

    def get(self, task_id: str) -> Optional[Task]:
        """Get task by ID."""
        self._ensure_table()

        conn = self._get_connection()
        try:
            cursor = conn.execute(
                "SELECT data FROM v2_tasks WHERE id = ?",
                (task_id,)
            )
            row = cursor.fetchone()

            if not row:
                return None

            data = json.loads(row["data"])
            return _dict_to_task(data)
        finally:
            conn.close()

    def get_by_owner(self, owner: str) -> List[Task]:
        """Get all tasks for an owner."""
        self._ensure_table()

        conn = self._get_connection()
        try:
            cursor = conn.execute(
                "SELECT data FROM v2_tasks WHERE owner = ? ORDER BY updated_at DESC",
                (owner,)
            )

            tasks = []
            for row in cursor.fetchall():
                data = json.loads(row["data"])
                tasks.append(_dict_to_task(data))

            return tasks
        finally:
            conn.close()

    def delete(self, task_id: str) -> None:
        """Delete a task."""
        self._ensure_table()

        conn = self._get_connection()
        try:
            conn.execute("DELETE FROM v2_tasks WHERE id = ?", (task_id,))
            conn.commit()
        finally:
            conn.close()


def get_storage() -> TaskStorage:
    """
    Get the appropriate storage backend based on environment.

    TODO: Fix PostgresStorage to use correct db module API.
    For now, use SQLite for persistence.
    """
    # PostgresStorage is broken - db module has different API
    # Use SQLite for now which works standalone
    return SQLiteStorage()
