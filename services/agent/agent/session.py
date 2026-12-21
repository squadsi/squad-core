"""
Session manager — PostgreSQL-backed (persistent across restarts)
"""
from datetime import datetime, timedelta, timezone

import db

SESSION_TIMEOUT_MINUTES = 60


# ── Helpers ────────────────────────────────────────────────────────────
def _get(phone: str) -> dict | None:
    """Get session with timeout check."""
    session = db.get_chat_session(phone)
    if not session:
        return None

    # Timeout check
    last = session.get("last_active")
    if last:
        if isinstance(last, str):
            last = datetime.fromisoformat(last)
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) - last > timedelta(minutes=SESSION_TIMEOUT_MINUTES):
            db.delete_chat_session(phone)
            return None

    return {
        "project_id": session.get("project_id"),
        "history": session.get("history") or [],
        "meta": session.get("meta") or {},
        "last_active": last,
    }


def _get_raw(phone: str) -> dict | None:
    """Fetch without timeout check (for meta)."""
    return db.get_chat_session(phone)


def _upsert(phone: str, project_id: str | None, history: list, meta: dict = None):
    """Create or update a session."""
    session = _get_raw(phone)
    existing_meta = {}
    if session:
        existing_meta = session.get("meta") or {}
    merged_meta = {**existing_meta, **(meta or {})}
    db.upsert_chat_session(phone, project_id, history, merged_meta)


def _delete(phone: str):
    """Delete a session."""
    db.delete_chat_session(phone)


# ── Public API ─────────────────────────────────────────────────────────
def set_project(phone: str, project_id: str | None):
    """Set or update the project for a session."""
    session = _get_raw(phone)
    if session:
        db.update_chat_session(phone, project_id=project_id, history=[])
    else:
        db.upsert_chat_session(phone, project_id, [], {})


def _to_str(content) -> str:
    """Converts any content (string / list of blocks) to a clean string."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                parts.append(block.get("text", ""))
            elif hasattr(block, "text"):
                parts.append(block.text)
        return "".join(parts)
    return str(content) if content is not None else ""


def add_message(phone: str, role: str, content, project_name: str = "", lang: str = "en"):
    """Add a message to the session history."""
    from .summarizer import should_summarize, summarize_history
    session = _get(phone)
    if not session:
        return
    history = session["history"]
    # Always save content as a clean string
    history.append({"role": role, "content": _to_str(content)})

    # Auto-summarize when exceeding the limit
    if should_summarize(history):
        history = summarize_history(history, project_name=project_name, lang=lang)

    db.update_chat_session(phone, history=history)


def get_history(phone: str) -> list:
    """Get the conversation history for a phone number."""
    session = _get(phone)
    if not session:
        return []
    # Clean any old content saved as a list
    history = []
    for msg in session["history"]:
        history.append({
            "role": msg["role"],
            "content": _to_str(msg.get("content", ""))
        })
    return history


def get_project_id(phone: str) -> str | None:
    """Get the project ID for a session."""
    session = _get(phone)
    return session["project_id"] if session else None


def clear_session(phone: str, keep_workspace: bool = None):
    """
    Clears session history and meta.
    keep_workspace:
      None  → decides based on workspace_mode setting
      True  → always keep workspace (manual mode)
      False → always clear workspace (per_task mode)
    """
    if keep_workspace is None:
        try:
            from settings.user_settings import get_workspace_mode
            keep_workspace = (get_workspace_mode(phone) == "manual")
        except Exception:
            keep_workspace = False  # default: per_task

    session = _get_raw(phone)
    if session:
        old_meta = session.get("meta") or {}
        old_project = session.get("project_id")
        keep_meta = {}
        if keep_workspace:
            for _k in ("workspace_id",):
                if old_meta.get(_k):
                    keep_meta[_k] = old_meta[_k]
        _delete(phone)
        if keep_meta or (keep_workspace and old_project):
            _upsert(phone, old_project if keep_workspace else None, [], keep_meta)
    else:
        _delete(phone)


def set_meta(phone: str, key: str, value):
    """Saves a value in session meta — creates session if none exists."""
    session = _get_raw(phone)
    if not session:
        # Create empty session with the required meta
        db.upsert_chat_session(phone, None, [], {key: value})
        return

    meta = session.get("meta") or {}
    meta[key] = value
    db.update_chat_session(phone, meta=meta)


def get_meta(phone: str, key: str, default=None):
    """Gets a value from session meta."""
    session = _get(phone)
    if not session:
        return default
    return session.get("meta", {}).get(key, default)


def get_all_active() -> list[dict]:
    """For admin panel — all active sessions."""
    sessions = db.get_active_chat_sessions(SESSION_TIMEOUT_MINUTES)
    return [
        {
            "phone": s["phone"],
            "project_id": s.get("project_id"),
            "last_active": s.get("last_active").isoformat() if s.get("last_active") else None
        }
        for s in sessions
    ]
