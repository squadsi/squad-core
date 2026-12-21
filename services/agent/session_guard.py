"""session_guard.py — DB-level guards for v2 session state (week-3 item 9).

* create race (audit B6): alembic 088 adds UNIQUE (tenant_id, phone) over
  ACTIVE non-clar_ sessions; db.create_v2_session catches the loser's
  UniqueViolation and returns the WINNER's row via create_race_winner().
* compare-and-swap (audit B8):
  - cas_v2_session_state(sid, expected, new): UPDATE … WHERE id AND state =
    ANY(expected) RETURNING — None when another writer moved the state first.
  - db.update_v2_session consults cas_guard_sql: a
    write of a NON-terminal state only matches non-terminal rows (atomic, same
    statement), so a stale background task can never resurrect a cancelled /
    failed / completed session. shadow = log what 'on' would reject; off =
    legacy blind write.
"""
from __future__ import annotations

import sys
from typing import Iterable, Optional

from observability.logging import get_logger
from v2.states import SESSION_TERMINAL

_logger = get_logger("squadcode.session_guard")

# v2/states.py is the single source; 'closed' is the legacy terminal value
# db.create_v2_session / get_active_v2_session also treat as closed.
SESSION_TERMINAL_STATES = frozenset(SESSION_TERMINAL | {"closed"})
SESSION_TERMINAL_SQL = "('completed', 'expired', 'failed', 'cancelled', 'closed')"
_CLOSED_AT_STATES = frozenset(SESSION_TERMINAL)


def session_cas_mode() -> str:
    """off (default) | shadow | on."""
    return "on"


def _caller() -> str:
    """First frame outside db.py / this module — the code that wrote the state."""
    f = sys._getframe(1) if hasattr(sys, "_getframe") else None
    while f is not None:
        fn = f.f_code.co_filename.rsplit("/", 1)[-1]
        if fn not in ("session_guard.py", "db.py"):
            return f"{fn}:{f.f_code.co_name}:{f.f_lineno}"
        f = f.f_back
    return "?"


def _log(event: str, session_id: str, from_state, to_state, level: str = "warning") -> None:
    msg = (f"[session_cas] {event} sid={str(session_id)[:12]} "
           f"from={from_state} to={to_state} caller={_caller()}")
    (_logger.warning if level == "warning" else _logger.info)(msg)


def cas_guard_sql(session_id: str, new_state) -> str:
    """Extra WHERE clause for update_v2_session ("" = unguarded)."""
    if new_state is None or new_state in SESSION_TERMINAL_STATES:
        return ""
    mode = session_cas_mode()
    if mode == "on":
        return f" AND state NOT IN {SESSION_TERMINAL_SQL}"
    if mode == "shadow":
        _shadow_check(session_id, new_state)
    return ""


def _shadow_check(session_id: str, new_state: str) -> None:
    """Shadow: log a write 'on' would reject. Never raises."""
    import db  # noqa: PLC0415
    try:
        with db.get_cursor() as cur:
            cur.execute("SELECT state FROM v2_sessions WHERE id = %s", (session_id,))
            r = cur.fetchone()
    except Exception as e:  # noqa: BLE001
        _logger.warning(f"[session_cas] shadow check failed sid={str(session_id)[:12]}: {e}")
        return
    cur_state = dict(r).get("state") if r else None
    if cur_state in SESSION_TERMINAL_STATES:
        _log("session_cas_would_reject", session_id, cur_state, new_state)


def cas_rejected(session_id: str, new_state) -> Optional[dict]:
    """update_v2_session's guarded UPDATE matched nothing: return the current
    (terminal) row unchanged — callers see the truth on their next read."""
    import db  # noqa: PLC0415
    current = db.get_v2_session_by_id(session_id)
    if current:
        _log("session_cas_rejected", session_id, current.get("state"), new_state)
    return current


def cas_v2_session_state(session_id: str, expected: Iterable[str] | str,
                         new_state: str, **extra) -> Optional[dict]:
    """Compare-and-swap a session's state. Returns the updated row, or None
    when the session is not in an expected state (another writer won).
    `extra` sets other plain columns in the same statement."""
    from psycopg2.extras import Json  # noqa: PLC0415

    import db  # noqa: PLC0415
    exp = [expected] if isinstance(expected, str) else list(expected or [])
    if not exp:
        raise ValueError("cas_v2_session_state: expected states required")
    bad = [k for k in extra if k not in db._V2_SESSION_COLUMNS or k == "state"]
    if bad:
        raise ValueError(f"cas_v2_session_state: bad column(s) {bad}")
    sets = ["state = %s", "updated_at = NOW()"]
    vals: list = [new_state]
    for k, v in extra.items():
        sets.append(f"{k} = %s")
        vals.append(Json(v) if isinstance(v, (dict, list)) else v)
    if new_state in _CLOSED_AT_STATES:
        sets.append("completed_at = COALESCE(completed_at, NOW())")
    vals.extend([session_id, exp])
    with db.get_cursor() as cur:
        cur.execute(f"UPDATE v2_sessions SET {', '.join(sets)} "
                    f"WHERE id = %s AND state = ANY(%s) RETURNING *", vals)
        row = cur.fetchone()
    if not row:
        _log("session_cas_conflict", session_id, f"not-in:{exp}", new_state, level="info")
        return None
    return dict(row)


def create_race_winner(tenant_id: str, phone: str, channel: str = "", chat_id: str = "") -> dict:
    """The concurrent create that WON the unique index: the active non-clar_
    session for (tenant, phone). Raises if (impossibly) none exists."""
    import db  # noqa: PLC0415
    from v2.session_isolation import create_scope  # noqa: PLC0415 — the same thread's winner
    xw, xp, _cols = create_scope(channel, chat_id) if channel else ("", (), {})
    with db.get_cursor() as cur:
        cur.execute(
            "SELECT * FROM v2_sessions WHERE tenant_id = %s AND phone = %s "
            f"AND state NOT IN {SESSION_TERMINAL_SQL} AND left(id, 5) <> 'clar_'{xw} "
            "ORDER BY created_at DESC LIMIT 1",
            (tenant_id, phone, *xp),
        )
        winner = cur.fetchone()
        if not winner and xw:   # the per-person guard (088) is still in place: its winner
            _logger.warning("[session] thread-scoped create hit the per-person guard — legacy winner")
            cur.execute(
                "SELECT * FROM v2_sessions WHERE tenant_id = %s AND phone = %s "
                f"AND state NOT IN {SESSION_TERMINAL_SQL} AND left(id, 5) <> 'clar_' "
                "ORDER BY created_at DESC LIMIT 1", (tenant_id, phone))
            winner = cur.fetchone()
    if not winner:
        raise RuntimeError("create_v2_session: unique conflict but no active winner row")
    _logger.info(f"[session] create race lost for …{(phone or '')[-4:]} — returning "
                 f"winner {dict(winner).get('id', '?')[:12]}")
    return dict(winner)
