"""
telemetry.py — Structured telemetry for agent operations.
Persisted to PostgreSQL telemetry table.
"""
import time
import uuid
from dataclasses import dataclass, field
from typing import Optional

import db


@dataclass
class AgentTelemetry:
    session_id: str
    phone: str
    task_type: str = "unknown"
    project_id: str = ""
    mode: str = "autopilot"          # autopilot | collaborate | cross_project
    start_time: float = field(default_factory=time.time)
    end_time: float = 0.0
    tool_calls: int = 0
    evidence_count: int = 0
    evidence_quality: float = 0.0
    execution_blocked: bool = False
    block_reason: str = ""
    pr_created: bool = False
    pr_url: str = ""
    error: str = ""
    hallucination_detected: bool = False
    task_text: str = ""

    @property
    def duration_seconds(self) -> float:
        if self.end_time:
            return self.end_time - self.start_time
        return time.time() - self.start_time

    def finish(self, error: str = ""):
        self.end_time = time.time()
        if error:
            self.error = error

    def log(self):
        """Write to PostgreSQL telemetry table."""
        try:
            with db.get_cursor() as cur:
                cur.execute("""
                    INSERT INTO telemetry (
                        session_id, phone, task_type, project_id, mode,
                        start_time, end_time, duration_seconds, tool_calls,
                        evidence_count, evidence_quality, execution_blocked,
                        block_reason, pr_created, pr_url, error,
                        hallucination_detected, task_text
                    ) VALUES (
                        %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s
                    )
                """, (
                    self.session_id, self.phone, self.task_type, self.project_id,
                    self.mode, self.start_time, self.end_time, self.duration_seconds,
                    self.tool_calls, self.evidence_count, self.evidence_quality,
                    self.execution_blocked, self.block_reason, self.pr_created,
                    self.pr_url, self.error, self.hallucination_detected, self.task_text,
                ))
        except Exception as e:
            print(f"[telemetry] log error: {e}")


# In-memory active sessions
_active: dict[str, AgentTelemetry] = {}


def new_session(phone: str, task: str, project_id: str, mode: str) -> AgentTelemetry:
    """Start tracking a new agent operation."""
    try:
        from agent.task_classifier import classify_task
        profile = classify_task(task)
        task_type = profile.task_type
    except Exception:
        task_type = "unknown"

    session_id = str(uuid.uuid4())[:8]
    t = AgentTelemetry(
        session_id=session_id,
        phone=phone,
        task_type=task_type,
        project_id=project_id,
        mode=mode,
        task_text=task[:200],
    )
    _active[session_id] = t
    return t


def get_session(session_id: str) -> Optional[AgentTelemetry]:
    return _active.get(session_id)


def end_session(session_id: str, **kwargs):
    """End session, write to log."""
    t = _active.pop(session_id, None)
    if t:
        for k, v in kwargs.items():
            if hasattr(t, k):
                setattr(t, k, v)
        t.finish()
        t.log()
