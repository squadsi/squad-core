"""
quality/logger.py — Quality Event Logger for Squad

Logs every event: incoming message, classification, tool calls, response, CI result
Stored in PostgreSQL for multi-tenant SaaS.
"""

import db


def init_db():
    """Initialize quality tables — handled by db.init_schema()"""
    print("[quality] DB initialized")


# ── Event logging ──────────────────────────────────────────────────

def log_event(event_type: str, phone: str = None, project_id: str = None,
              data: dict = None, session_id: str = None):
    """Log event to DB."""
    try:
        db.log_quality_event(
            event_type=event_type,
            phone=phone,
            project_id=project_id,
            data=data,
            session_id=session_id
        )
    except Exception as e:
        print(f"[quality] log_event error: {e}")


def log_message(phone: str, text: str, msg_type: str, project_id: str = None):
    """Incoming message with its classification."""
    log_event("message", phone=phone, project_id=project_id, data={
        "text": text[:300],
        "msg_type": msg_type,
    })


def log_tool_calls(phone: str, project_id: str, tool_names: list, count: int):
    """Number of tool calls used."""
    log_event("tool_call", phone=phone, project_id=project_id, data={
        "tools": tool_names,
        "count": count,
    })


def log_response(phone: str, project_id: str, response: str,
                 tool_count: int = 0, duration_sec: float = 0):
    """Agent response with metrics."""
    log_event("response", phone=phone, project_id=project_id, data={
        "response_preview": response[:200] if response else "",
        "tool_count": tool_count,
        "duration_sec": round(duration_sec, 2),
    })


def log_fix_result(phone: str, project_id: str, pr_url: str,
                   branch: str, files_changed: list, ci_passed: bool = None):
    """Fix result (PR)."""
    log_event("fix", phone=phone, project_id=project_id, data={
        "pr_url": pr_url,
        "branch": branch,
        "files": files_changed,
        "ci_passed": ci_passed,
    })


def log_ci_result(phone: str, project_id: str, branch: str,
                  status: str, conclusion: str):
    """CI result."""
    log_event("ci_result", phone=phone, project_id=project_id, data={
        "branch": branch,
        "status": status,
        "conclusion": conclusion,
    })


def log_error(phone: str, project_id: str, error_type: str, message: str):
    """Error in agent."""
    log_event("error", phone=phone, project_id=project_id, data={
        "error_type": error_type,
        "message": message[:300],
    })


# ── Queries ──────────────────────────────────────────────────────

def get_recent_events(limit: int = 50, event_type: str = None) -> list:
    """Get recent quality events."""
    return db.get_recent_quality_events(limit=limit, event_type=event_type)


def get_stats(hours: int = 24) -> dict:
    """Statistics for the last N hours."""
    stats = db.get_quality_stats(hours=hours)

    return {
        "hours": hours,
        "total_events": (stats.get("messages") or 0) + (stats.get("tool_calls") or 0) +
                        (stats.get("fixes") or 0) + (stats.get("errors") or 0),
        "messages": stats.get("messages") or 0,
        "fixes": stats.get("fixes") or 0,
        "errors": stats.get("errors") or 0,
        "avg_tool_calls": round(stats.get("avg_score") or 0, 1),
        "error_breakdown": [],  # TODO: Implement in db.py if needed
    }


# init on import
try:
    init_db()
except Exception as _e:
    print(f"[quality] init failed: {_e}")
