"""
user_settings.py — per-user preferences backed by PostgreSQL.
  - mode: autopilot | collaborate
  - workspace_mode: per_task | manual
"""
from datetime import datetime, timezone

import db

VALID_MODES           = {"autopilot", "collaborate"}
VALID_WORKSPACE_MODES = {"per_task", "manual"}


def _get(phone: str) -> dict:
    with db.get_cursor() as cur:
        cur.execute("SELECT * FROM user_settings WHERE phone=%s", (phone,))
        row = cur.fetchone()
        return dict(row) if row else {}


def _upsert(phone: str, **fields):
    with db.get_cursor() as cur:
        cur.execute("""
            INSERT INTO user_settings (phone, updated_at, {cols})
            VALUES (%s, %s, {vals})
            ON CONFLICT (phone) DO UPDATE SET {sets}, updated_at=EXCLUDED.updated_at
        """.format(
            cols=", ".join(fields.keys()),
            vals=", ".join(["%s"] * len(fields)),
            sets=", ".join(f"{k}=EXCLUDED.{k}" for k in fields),
        ), (phone, datetime.now(timezone.utc), *fields.values()))


def get_mode(phone: str) -> str:
    return _get(phone).get("mode", "autopilot")


def set_mode(phone: str, mode: str) -> bool:
    if mode not in VALID_MODES:
        return False
    _upsert(phone, mode=mode)
    return True


def get_workspace_mode(phone: str) -> str:
    return _get(phone).get("workspace_mode", "per_task")


def set_workspace_mode(phone: str, mode: str) -> bool:
    if mode not in VALID_WORKSPACE_MODES:
        return False
    _upsert(phone, workspace_mode=mode)
    return True
