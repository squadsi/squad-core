"""
api/agent_status.py — Centralized agent status collector.

Collects health, state, and metrics from all Squad agents
into a single dashboard payload.
"""

import time
from datetime import datetime, timezone

_PROCESS_START = time.time()


def _safe(fn, default=None):
    """Run a collector safely — never let one agent crash the whole status."""
    try:
        return fn()
    except Exception as e:
        return default or {"status": "down", "error": str(e)[:200]}


def _ts(dt) -> str:
    """Convert datetime to ISO string."""
    if not dt:
        return ""
    if isinstance(dt, str):
        return dt
    return dt.isoformat()


def _collect_session_orchestrator() -> dict:
    import db
    from observability.error_buffer import get_recent_errors_from_buffer
    with db.get_cursor() as cur:
        cur.execute("""
            SELECT state, COUNT(*) as cnt FROM v2_sessions
            WHERE state NOT IN ('completed', 'failed', 'cancelled', 'expired')
            GROUP BY state
        """)
        states = {r["state"]: r["cnt"] for r in cur.fetchall()}

    errors = get_recent_errors_from_buffer()
    return {
        "name": "Session Orchestrator",
        "id": "session_orchestrator",
        "category": "daemon",
        "status": "healthy" if not errors else "degraded",
        "uptime_seconds": round(time.time() - _PROCESS_START),
        "error_count": len(errors),
        "recent_errors": errors[-5:],
        "metrics": {
            "active_sessions": states,
            "total_active": sum(states.values()),
        },
    }


def _collect_recovery_agent() -> dict:
    import db
    from v2.recovery_agent import CHECK_INTERVAL, STALE_TIMEOUTS, _recovery_retries
    is_leader = False
    try:
        import os
        with db.get_cursor() as cur:
            cur.execute("""
                SELECT content, updated_at FROM workspace_files
                WHERE tenant_id = '__system__' AND scope = 'lock' AND file_name = 'pid'
            """)
            row = cur.fetchone()
            if row:
                is_leader = row["content"] == str(os.getpid())
    except Exception:
        pass

    return {
        "name": "Recovery Agent",
        "id": "recovery_agent",
        "category": "daemon",
        "status": "healthy" if is_leader else "idle",
        "uptime_seconds": round(time.time() - _PROCESS_START),
        "error_count": 0,
        "recent_errors": [],
        "metrics": {
            "is_leader": is_leader,
            "retries_tracked": len(_recovery_retries),
            "check_interval_s": CHECK_INTERVAL,
            "stale_timeouts": STALE_TIMEOUTS,
        },
    }


def _collect_jira_poller() -> dict:
    try:
        from proactive.jira_poller import _beat_task, get_seen_tickets
        running = _beat_task is not None and not _beat_task.done()
        seen = len(get_seen_tickets())
    except Exception:
        running = False
        seen = 0

    return {
        "name": "Jira Poller",
        "id": "jira_poller",
        "category": "daemon",
        "status": "healthy" if running else "idle",
        "uptime_seconds": round(time.time() - _PROCESS_START) if running else None,
        "error_count": 0,
        "recent_errors": [],
        "metrics": {
            "beat_running": running,
            "seen_tickets": seen,
        },
    }


def _collect_indexer() -> dict:
    import db
    with db.get_cursor() as cur:
        cur.execute("SELECT project_id, file_count, indexed_at FROM index_meta")
        indexes = [dict(r) for r in cur.fetchall()]
        cur.execute("SELECT COUNT(*) as cnt FROM code_index")
        total_files = cur.fetchone()["cnt"]

    return {
        "name": "Code Indexer",
        "id": "indexer",
        "category": "event_driven",
        "status": "healthy" if indexes else "idle",
        "error_count": 0,
        "recent_errors": [],
        "metrics": {
            "indexed_projects": len(indexes),
            "total_files": total_files,
            "projects": [
                {
                    "project_id": idx["project_id"],
                    "files": idx["file_count"],
                    "indexed_at": _ts(idx["indexed_at"]),
                }
                for idx in indexes
            ],
        },
    }


def _collect_background_jobs() -> dict:
    import db
    with db.get_cursor() as cur:
        cur.execute("""
            SELECT status, COUNT(*) as cnt FROM background_jobs GROUP BY status
        """)
        jobs = {r["status"]: r["cnt"] for r in cur.fetchall()}

    return {
        "name": "Background Jobs",
        "id": "background_jobs",
        "category": "daemon",
        "status": "healthy",
        "uptime_seconds": round(time.time() - _PROCESS_START),
        "error_count": jobs.get("failed", 0),
        "recent_errors": [],
        "metrics": {
            "pending": jobs.get("pending", 0),
            "running": jobs.get("running", 0),
            "completed": jobs.get("completed", 0),
            "failed": jobs.get("failed", 0),
        },
    }


def _collect_model_status() -> dict:
    # Source of truth for per-stage model order is `stage_model_config`
    # (see migrations 030 / 037). The legacy _ACTIVE_PLAN / _LITELLM_MODELS
    # symbols were removed 2026-05-05 along with MODEL_PLAN.
    #
    # 2026-06-08 — the process-local resolver memo
    # (`_litellm_working_models`) was removed because it could lock the
    # resolver onto priority 2 for 5 min after a single transient
    # `_provider_creds_present` blip. The DB chain is now the only memo
    # in the path (60s TTL inside v2.stage_models).
    db_chains: dict[str, list[str]] = {}
    try:
        from v2.stage_models import list_all as _list_all
        for row in _list_all():
            db_chains.setdefault(row["stage"], []).append(row["model_id"])
    except Exception:
        # DB unreachable — surface as empty so the admin panel sees
        # "no DB rows" instead of crashing the status endpoint.
        db_chains = {}

    return {
        "name": "LLM Models",
        "id": "llm_models",
        "category": "per_request",
        "status": "healthy" if db_chains else "idle",
        "error_count": 0,
        "recent_errors": [],
        "metrics": {
            "source": "stage_model_config",
            "stages": db_chains,
        },
    }


def _collect_simple_agent(name: str, agent_id: str, module_path: str) -> dict:
    """Check if a per-request agent module is importable."""
    try:
        __import__(module_path)
        return {
            "name": name,
            "id": agent_id,
            "category": "per_request",
            "status": "healthy",
            "error_count": 0,
            "recent_errors": [],
            "metrics": {},
        }
    except Exception as e:
        return {
            "name": name,
            "id": agent_id,
            "category": "per_request",
            "status": "down",
            "error_count": 1,
            "recent_errors": [{"message": str(e)[:200], "ts": datetime.now(timezone.utc).isoformat()}],
            "metrics": {},
        }


def _collect_circuits() -> dict:
    """Collect circuit breaker states."""
    try:
        from reliability.circuit_breaker import circuit_status
        return circuit_status()
    except Exception:
        return {}


async def collect_all_agent_statuses() -> dict:
    """Aggregate all agent statuses into a single dashboard payload."""
    agents = []

    # Daemons
    agents.append(_safe(_collect_session_orchestrator, {"name": "Session Orchestrator", "id": "session_orchestrator", "status": "down"}))
    agents.append(_safe(_collect_recovery_agent, {"name": "Recovery Agent", "id": "recovery_agent", "status": "down"}))
    agents.append(_safe(_collect_jira_poller, {"name": "Jira Poller", "id": "jira_poller", "status": "down"}))
    agents.append(_safe(_collect_background_jobs, {"name": "Background Jobs", "id": "background_jobs", "status": "down"}))

    # Per-request agents
    agents.append(_safe(_collect_model_status, {"name": "LLM Models", "id": "llm_models", "status": "down"}))
    agents.append(_safe(lambda: _collect_simple_agent("Unified Analysis", "unified_analysis", "v2.agents.unified")))
    agents.append(_safe(lambda: _collect_simple_agent("Executor", "executor", "claude_runner")))
    agents.append(_safe(lambda: _collect_simple_agent("Reasoning Engine", "reasoning_engine", "v2.reasoning.engine")))
    agents.append(_safe(lambda: _collect_simple_agent("Vision Agent", "vision_agent", "v2.reasoning.vision")))
    agents.append(_safe(lambda: _collect_simple_agent("Language Layer", "language_layer", "v2.language_layer")))
    agents.append(_safe(lambda: _collect_simple_agent("Message Classifier", "classifier", "v2.orchestration.message_classifier")))
    agents.append(_safe(lambda: _collect_simple_agent("Router", "router", "v2.router")))

    # Event-driven
    agents.append(_safe(_collect_indexer, {"name": "Code Indexer", "id": "indexer", "status": "down"}))

    # Overall
    statuses = [a.get("status", "down") for a in agents]
    if all(s in ("healthy", "idle") for s in statuses):
        overall = "healthy"
    elif any(s == "down" for s in statuses):
        overall = "degraded"
    else:
        overall = "healthy"

    return {
        "overall_status": overall,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "uptime_seconds": round(time.time() - _PROCESS_START),
        "circuits": _safe(_collect_circuits, {}),
        "agents": agents,
    }
