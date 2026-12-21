"""
observability/error_buffer.py — in-memory error ring buffer (last 20) for
instant /status diagnostics.

Pure and dependency-free so the API edge can READ recent errors without
importing Core. Moved here from v2.orchestration.background_utils (which now
re-exports these for its own _safe_background writer).

NOTE: the buffer is process-local. In a split deployment (API vs worker) each
process has its own; cross-process error history must come from the error_log
table. This module only removes the API→Core import edge; the DB-backed
aggregation is a separate follow-up.
"""

import time as _time

# In-memory error buffer — last 20 errors for instant diagnostics via /status
_error_buffer: list[dict] = []
_ERROR_BUFFER_MAX = 20


def _log_error_to_buffer(
    component: str, error: str, session_id: str = "",
) -> None:
    """Add an error to the in-memory ring buffer. Idempotent + cheap."""
    _error_buffer.append({
        "component": component,
        "error": (error or "")[:300],
        "session_id": (session_id or "")[:12],
        "ts": _time.strftime("%H:%M:%S"),
    })
    if len(_error_buffer) > _ERROR_BUFFER_MAX:
        _error_buffer.pop(0)


def get_recent_errors_from_buffer() -> list[dict]:
    """Snapshot of the in-memory error buffer for /status diagnostics."""
    return list(_error_buffer)
