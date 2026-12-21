"""db_wal_schema.py - non-blocking column ensure for the inbound WAL table.

2026-10-20 incident: the first inbound message after the 17:04 deploy ran
    ALTER TABLE inbound_messages ADD COLUMN IF NOT EXISTS ...
(previously on EVERY message). ALTER takes ACCESS EXCLUSIVE even when the
column exists; it queued behind an open read transaction on the table and
every later INSERT/SELECT on inbound_messages queued behind the ALTER - all
intake stalled ~27 min (an approve sent 17:14:15 was processed 17:41:55).

Now:
  1. read information_schema first (no table lock) - when the columns exist,
     never issue DDL at all;
  2. only if missing: ALTER under lock_timeout (5s), so it can never wedge
     intake; on failure back off before trying again;
  3. once per process after success.
.
"""
from __future__ import annotations

import time

from observability.logging import get_logger

_log = get_logger("squadcode.db_wal_schema")
_columns_ok = False
_next_try_at = 0.0
_RETRY_BACKOFF_S = 60.0
_WANTED = ("action", "session_id")


def _row_name(r) -> str:
    return r["column_name"] if isinstance(r, dict) else r[0]


def ensure_wal_columns(get_cursor) -> None:
    """Idempotently add inbound_messages.action / session_id. Never raises,
    never blocks intake for more than lock_timeout."""
    global _columns_ok, _next_try_at
    once = True
    if once and (_columns_ok or time.monotonic() < _next_try_at):
        return
    try:
        with get_cursor() as cur:
            if once:
                cur.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'inbound_messages' AND column_name = ANY(%s)",
                    (list(_WANTED),),
                )
                have = {_row_name(r) for r in cur.fetchall()}
                missing = [c for c in _WANTED if c not in have]
                if not missing:
                    _columns_ok = True
                    return
                cur.execute("SET LOCAL lock_timeout = '5s'")
            else:
                missing = list(_WANTED)
            for col in missing:
                cur.execute(f"ALTER TABLE inbound_messages ADD COLUMN IF NOT EXISTS {col} TEXT")
        _columns_ok = True
        _log.info("wal.columns_added", columns=missing)
    except Exception as e:
        _next_try_at = time.monotonic() + _RETRY_BACKOFF_S
        _log.warning("wal.column_ensure_skipped", error=str(e)[:200])


def _reset_for_tests() -> None:
    global _columns_ok, _next_try_at
    _columns_ok = False
    _next_try_at = 0.0
