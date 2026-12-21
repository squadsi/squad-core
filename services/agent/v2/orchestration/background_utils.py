"""v2/orchestration/background_utils.py — generic async background helpers.

Extracted from session_orchestrator_v2.py / session_orchestrator.py
on 2026-04-28 so the canonical spec_orchestrator can use these helpers
without dragging the deprecated legacy modules into the import graph
(which fired their `[deprecated]` banners on every import).

Two responsibilities:

  * `_safe_background(coro, ...)` — wrap a coroutine in
    asyncio.create_task with structured exception handling: log to
    stdout, append to ring buffer, persist to error_log + session.data,
    and notify the user via wa_send so a crashed background task never
    leaves the user in silence.

  * `_log_error_to_buffer` / `get_recent_errors_from_buffer` —
    in-memory ring buffer (last 20 errors) for /status diagnostics.

Nothing here knows about sprints / user_stories / bugs — it's pure
plumbing reusable from any orchestrator.
"""
from __future__ import annotations

import asyncio
import time as _time

# Error ring buffer moved to the neutral observability.error_buffer so the
# API edge can read it without importing Core. Re-exported here for
# _safe_background (the writer) and back-compat.
from observability.error_buffer import (  # noqa: E402,F401
    _ERROR_BUFFER_MAX,
    _error_buffer,
    _log_error_to_buffer,
    get_recent_errors_from_buffer,
)


def _safe_background(
    coro, session_id: str = "", label: str = "background",
) -> asyncio.Task:
    """Wrap a coroutine in asyncio.create_task with exception logging.

    On unhandled exception:
      * stdout log with traceback
      * append to in-memory ring buffer (this module)
      * write to /tmp/sq_errors.log (last-resort, file write)
      * persist to v2_sessions.data.last_error / last_error_traceback
      * notify the user via wa_send (so a crashed background pipeline
        doesn't leave them in silence for 6 hours)
      * clear pending_intent so the next ✅ isn't blocked by a dead
        firing window
      * mark session 'failed'
    """
    async def _wrapper():
        try:
            await coro
        except Exception as _bg_err:
            import traceback
            _tb = traceback.format_exc()
            print(
                f"[{label}] UNHANDLED background exception for "
                f"{(session_id or '')[:8]}: {_bg_err}",
                flush=True,
            )
            print(_tb, flush=True)
            _log_error_to_buffer(label, str(_bg_err)[:300], session_id)
            try:
                with open("/tmp/sq_errors.log", "a") as _ef:
                    _ef.write(
                        f"\n=== {label} {(session_id or '')[:8]} ===\n"
                        f"{_bg_err}\n{_tb}\n"
                    )
            except Exception:
                pass
            if session_id:
                try:
                    from . import session_manager
                    session_manager.update(session_id, data={
                        "last_error": str(_bg_err)[:500],
                        "last_error_traceback": _tb[:2000],
                        "last_error_label": label,
                    })
                except Exception:
                    pass
                try:
                    import db as _bg_db
                    _sess_row = _bg_db.get_v2_session_by_id(session_id)
                    if _sess_row:
                        _phone = _sess_row.get("phone", "")
                        _channel = _sess_row.get("channel", "web") or "web"
                        _chat_id = _sess_row.get("chat_id", _phone) or _phone
                        if _phone:
                            try:
                                from shared import wa_send as _bg_wa_send
                                await _bg_wa_send(
                                    _phone,
                                    f"⚠️ Background work crashed ({label}): "
                                    f"{type(_bg_err).__name__}: {str(_bg_err)[:200]}\n\n"
                                    f"Send ❌ Cancel to clear, or send your "
                                    f"task again to retry.",
                                    channel=_channel, chat_id=_chat_id,
                                )
                            except Exception as _send_err:
                                print(
                                    f"[{label}] failed to notify user: "
                                    f"{_send_err}",
                                    flush=True,
                                )
                        try:
                            with _bg_db.get_cursor() as _cur:
                                _cur.execute(
                                    "UPDATE v2_sessions "
                                    "SET data = COALESCE(data, '{}'::jsonb) "
                                    "  - 'pending_intent', updated_at = NOW() "
                                    "WHERE id = %s",
                                    (session_id,),
                                )
                        except Exception:
                            pass
                except Exception:
                    pass
                try:
                    from . import session_manager
                    session_manager.close(session_id, "failed")
                except Exception:
                    pass
    task = asyncio.create_task(_wrapper())
    if session_id:   # paused/cancelled -> cancelled within seconds (halt_watch, 2026-10-29)
        from v2.orchestration import halt_watch
        halt_watch.register(session_id, task)
    return task
