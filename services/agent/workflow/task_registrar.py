"""
workflow/task_registrar.py
━━━━━━━━━━━━━━━━━━━━━━━━━
State 2: task_registered

Converts a validated IntakeResult into an official persisted Task.
Called AFTER awaiting_scope_confirmation (picker ✅).

Service function: register_task(intake_input, intake_result, ...) → RegisteredTask
"""
import json
import os
import sqlite3
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .intake_models import IntakeInput, IntakeResult
from .states import AdmissionStatus, State

DATA_PATH = Path(os.getenv("DATA_PATH", Path(__file__).parent.parent / "data"))
DB_PATH = DATA_PATH / "workflow.db"


# ── DB bootstrap ──────────────────────────────────────────────────────

def init_registrar_db():
    """
    Migrate tasks table + create task_state_payloads.
    Safe to call multiple times (IF NOT EXISTS + ADD COLUMN).
    """
    conn = sqlite3.connect(DB_PATH)
    # Add missing columns to tasks (SQLite: no IF NOT EXISTS on ALTER, guard manually)
    existing = {r[1] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
    add_cols = {
        "workspace_id":    "TEXT DEFAULT ''",
        "status":          "TEXT NOT NULL DEFAULT 'active'",
        "scope_confidence":"REAL DEFAULT 0.0",
        "created_by":      "TEXT DEFAULT ''",
        "channel":         "TEXT DEFAULT 'web'",
        "parent_task_id":  "TEXT",
    }
    for col, typedef in add_cols.items():
        if col not in existing:
            conn.execute(f"ALTER TABLE tasks ADD COLUMN {col} {typedef}")

    conn.executescript("""
        CREATE TABLE IF NOT EXISTS task_state_payloads (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id     TEXT NOT NULL,
            state       TEXT NOT NULL,
            payload     TEXT NOT NULL,    -- JSON snapshot
            created_at  TEXT NOT NULL,
            FOREIGN KEY (task_id) REFERENCES tasks(task_id)
        );
        CREATE INDEX IF NOT EXISTS idx_tsp_task ON task_state_payloads(task_id);
    """)
    conn.commit()
    conn.close()


# ── Result dataclass ──────────────────────────────────────────────────

@dataclass
class RegisteredTask:
    task_id:          str
    workspace_id:     str
    project_id:       str
    task_type:        str
    risk_level:       str
    scope_confidence: float
    created_by:       str
    ready_for_next:   bool
    warning:          Optional[str] = None   # accepted_with_uncertainty message

    def to_dict(self) -> dict:
        return asdict(self)


# ── Validation ────────────────────────────────────────────────────────

class RegistrationError(Exception):
    """Business-level registration failure (invalid intake, missing scope)."""

class RegistrationInfraError(Exception):
    """Infra/DB failure — NOT a workflow BLOCKED event."""


def _validate_admission(intake_result: IntakeResult):
    ok = {AdmissionStatus.ACCEPTED, AdmissionStatus.ACCEPTED_WITH_UNCERTAINTY}
    if intake_result.admission_status not in ok:
        raise RegistrationError(
            f"Cannot register task: intake status is "
            f"'{intake_result.admission_status.value}' (expected accepted)"
        )


def _validate_scope(intake_result: IntakeResult):
    proj_id = (intake_result.scope.project_id if intake_result.scope else "") or ""
    if not proj_id:
        raise RegistrationError(
            "Cannot register task: no project_id in intake scope. "
            "User must confirm scope via picker first."
        )
    return proj_id


# ── Core service ──────────────────────────────────────────────────────

def register_task(
    intake_input:  IntakeInput,
    intake_result: IntakeResult,
    actor_phone:   str,
    workspace_id:  str = "",
    channel:       str = "web",
    parent_task_id: Optional[str] = None,
) -> RegisteredTask:
    """
    Official task registration — called once, after scope is confirmed.

    Flow: awaiting_scope_confirmation → task_registered

    Raises RegistrationError on business failures.
    Raises RegistrationInfraError on DB failures.
    """
    # Step 1 — Validate admission
    _validate_admission(intake_result)

    # Step 2 — Validate scope finality
    project_id = _validate_scope(intake_result)

    # Step 3 — Generate task identity
    task_id = f"tsk_{uuid.uuid4().hex[:10]}"
    now = datetime.now(timezone.utc).isoformat()

    # Step 4 — Map intake types to DB enums safely
    risk_val  = intake_result.risk_candidate or "medium"
    type_val  = intake_result.task_type_candidate or "unknown"
    if hasattr(risk_val, "value"):
        risk_val = risk_val.value
    if hasattr(type_val, "value"):
        type_val = type_val.value

    scope_conf = intake_result.scope.confidence if intake_result.scope else 0.0

    # Step 5 — Persist task header
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.execute("""
            INSERT INTO tasks (
                task_id, phone, project_id, workspace_id, repo_scope,
                state, status, risk_level, task_type,
                raw_request, normalized, scope_confidence,
                created_by, channel, parent_task_id,
                data, created_at, updated_at
            ) VALUES (?,?,?,?,?, ?,?,?,?, ?,?,?, ?,?,?, ?,?,?)
        """, (
            task_id,
            actor_phone,
            project_id,
            workspace_id,
            json.dumps(getattr(intake_result.scope, "repo_candidates", []) or []),
            State.TASK_REGISTERED.value,
            "active",
            risk_val,
            type_val,
            intake_input.text,
            intake_result.normalized_request or intake_input.text,
            scope_conf,
            actor_phone,
            channel,
            parent_task_id,
            json.dumps({}),
            now, now,
        ))

        # Step 6 — Persist intake snapshot to task_state_payloads
        _persist_intake_snapshot(conn, task_id, intake_input, intake_result, now)

        # Step 7 — Audit trace: task.created
        conn.execute("""
            INSERT INTO traces (task_id, timestamp, from_state, to_state,
                                actor, action, reason, artifacts)
            VALUES (?,?,?,?,?,?,?,?)
        """, (
            task_id, now,
            State.AWAITING_SCOPE_CONFIRMATION.value,  # confirmed via picker
            State.TASK_REGISTERED.value,
            actor_phone, "task.created",
            "Task officially registered after scope confirmation",
            json.dumps({
                "admission_status":  intake_result.admission_status.value,
                "task_type":         type_val,
                "risk_level":        risk_val,
                "scope_confidence":  scope_conf,
                "project_id":        project_id,
                "workspace_id":      workspace_id,
            })
        ))

        # Audit trace: task.state.entered
        conn.execute("""
            INSERT INTO traces (task_id, timestamp, from_state, to_state,
                                actor, action, reason, artifacts)
            VALUES (?,?,?,?,?,?,?,?)
        """, (
            task_id, now,
            State.AWAITING_SCOPE_CONFIRMATION.value,
            State.TASK_REGISTERED.value,
            "system", "task.state.entered",
            "Entered task_registered state",
            json.dumps({"state": State.TASK_REGISTERED.value})
        ))

        # Audit trace: task.intake.persisted
        conn.execute("""
            INSERT INTO traces (task_id, timestamp, from_state, to_state,
                                actor, action, reason, artifacts)
            VALUES (?,?,?,?,?,?,?,?)
        """, (
            task_id, now,
            State.TASK_REGISTERED.value,
            State.TASK_REGISTERED.value,
            "system", "task.intake.persisted",
            "Intake decision trail persisted to task_state_payloads",
            json.dumps({
                "admission_status": intake_result.admission_status.value,
                "task_type":        type_val,
                "risk_level":       risk_val,
                "scope_confidence": scope_conf,
            })
        ))

        conn.commit()
        conn.close()

    except sqlite3.Error as e:
        raise RegistrationInfraError(f"DB failure during task registration: {e}") from e

    # Determine warning for accepted_with_uncertainty
    warning = None
    if intake_result.admission_status == AdmissionStatus.ACCEPTED_WITH_UNCERTAINTY:
        warning = (
            f"⚠️ Task created with partial confidence "
            f"({scope_conf:.0%}) — evidence phase will confirm final source."
        )

    print(
        f"[task_registered] {task_id} | project={project_id} "
        f"| type={type_val} | risk={risk_val} | conf={scope_conf:.2f}"
    )

    return RegisteredTask(
        task_id=task_id,
        workspace_id=workspace_id,
        project_id=project_id,
        task_type=type_val,
        risk_level=risk_val,
        scope_confidence=scope_conf,
        created_by=actor_phone,
        ready_for_next=True,
        warning=warning,
    )


# ── Intake snapshot ───────────────────────────────────────────────────

def _persist_intake_snapshot(conn, task_id: str, intake_input: IntakeInput,
                              intake_result: IntakeResult, now: str):
    """Persist full intake decision trail to task_state_payloads."""
    scope = intake_result.scope

    payload = {
        "intake_result": {
            "admission_status":      intake_result.admission_status.value,
            "task_type_candidate":   getattr(intake_result.task_type_candidate, "value",
                                             intake_result.task_type_candidate),
            "task_type_confidence":  intake_result.task_type_confidence,
            "sensitive_areas":       [
                a.value if hasattr(a, "value") else a
                for a in (intake_result.sensitive_areas or [])
            ],
            "risk_candidate":        getattr(intake_result.risk_candidate, "value",
                                             intake_result.risk_candidate),
            "risk_score":            intake_result.risk_score,
            "risk_reasons":          intake_result.risk_reasons or [],
            "scope": {
                "project_id":        scope.project_id if scope else "",
                "confidence":        scope.confidence if scope else 0.0,
                "reason":            scope.reason if scope else "",
                "repo_candidates":   getattr(scope, "repo_candidates", []) if scope else [],
            } if scope else {},
            "block_reason":          intake_result.block_reason,
            "workspace_candidates":  [
                {"id": w.workspace_id, "name": w.name}
                for w in (intake_result.workspace_candidates or [])
            ],
            "project_candidates":    [
                {"id": p.project_id, "name": p.name, "confidence": p.confidence}
                for p in (intake_result.project_candidates or [])
            ],
        },
        "intake_input": {
            "text":       intake_input.text[:500],
            "channel":    intake_input.channel,
            "actor_id":   intake_input.actor.actor_id if intake_input.actor else "",
        },
    }

    conn.execute("""
        INSERT INTO task_state_payloads (task_id, state, payload, created_at)
        VALUES (?, ?, ?, ?)
    """, (task_id, State.TASK_REGISTERED.value, json.dumps(payload), now))


# ── Read helpers ──────────────────────────────────────────────────────

def get_intake_snapshot(task_id: str) -> Optional[dict]:
    """Return the intake payload snapshot for a task."""
    conn = sqlite3.connect(DB_PATH)
    row = conn.execute("""
        SELECT payload FROM task_state_payloads
        WHERE task_id=? AND state=?
        ORDER BY id DESC LIMIT 1
    """, (task_id, State.TASK_REGISTERED.value)).fetchone()
    conn.close()
    if not row:
        return None
    try:
        return json.loads(row[0])
    except Exception:
        return None


def get_task_full(task_id: str) -> Optional[dict]:
    """Get task with full fields including new columns."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
    conn.close()
    if not row:
        return None
    d = dict(row)
    for f in ("repo_scope", "data", "block_info"):
        if d.get(f):
            try:
                d[f] = json.loads(d[f])
            except Exception:
                pass
    return d


def format_registration_msg(reg: RegisteredTask, lang: str = "en") -> str:
    """WhatsApp-friendly task_registered confirmation message."""
    risk_emoji = {"critical": "🔴", "high": "🟠", "medium": "🟡", "low": "🟢"}.get(
        reg.risk_level, "⚪"
    )
    type_labels = {
        "bug_fix": "Bug Fix",
        "feature": "New Feature",
        "pricing": "Pricing",
        "auth_change": "Auth/Permissions",
        "ui_text_edit": "UI Text",
        "refactor": "Refactor",
        "config_change": "Config",
        "database_change": "Database",
        "unknown": "General",
    }
    type_label = type_labels.get(reg.task_type, reg.task_type)

    lines = [
        f"📋 *Task Registered* — `{reg.task_id}`",
        "",
        f"📁 Project: *{reg.project_id}*",
        f"🏷️ Type: {type_label}",
        f"{'Risk:'} {risk_emoji} {reg.risk_level.upper()}",
        f"🎯 Scope accuracy: {reg.scope_confidence:.0%}",
        "",
        "⏳ _Next: collecting evidence..._",
    ]
    if reg.warning:
        lines.insert(1, reg.warning)

    return "\n".join(lines)
