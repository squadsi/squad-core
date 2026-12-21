"""106_project_threads — ONE chat thread per project per chat (additive, empty).

Owner ask 2026-10-30 (Alex): "the project's steps come back as new messages —
make everything related to the project a thread under it". One row per
(tenant, initiative, channel, chat): the root message («📁 مشروع <name>» +
a live status line, edited in place) that every project message replies to
(Slack thread_ts / Telegram reply_to_message_id). Written by
initiatives/threads.py only.

  root_ts           Slack ts / Telegram message_id of the root
  status_text       the status block last written on the root (edited only on change)
  ping_ts / ping_at the one top-level "⏳ مشروع X بحاجة جوابك" ping (≤ 1 per 30 min)
  owner_replied_at  the person wrote in the thread (Slack: they now follow it,
                    so thread replies notify them — no ping needed)

Lock safety: CREATE TABLE IF NOT EXISTS on a new, empty table; no FKs to hot
tables (tenant / initiative enforced in code); lock_timeout 3s + retries in an
autocommit block.

Revision ID: 106
Revises: 105
"""
import time

from alembic import op

revision = "106"
down_revision = "105"
branch_labels = None
depends_on = None

_LOCK_TIMEOUT = "3s"

NEW_TABLES = (
    ("project_threads", """
        CREATE TABLE IF NOT EXISTS project_threads (
            id                BIGSERIAL PRIMARY KEY,
            tenant_id         TEXT NOT NULL CHECK (tenant_id <> ''),
            initiative_id     TEXT NOT NULL CHECK (initiative_id <> ''),
            channel           TEXT NOT NULL CHECK (channel IN ('slack', 'telegram')),
            chat_id           TEXT NOT NULL CHECK (chat_id <> ''),
            root_ts           TEXT NOT NULL CHECK (root_ts <> ''),
            lang              TEXT,
            status_text       TEXT,
            ping_ts           TEXT,
            ping_at           TIMESTAMPTZ,
            owner_replied_at  TIMESTAMPTZ,
            created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
            UNIQUE (tenant_id, initiative_id, channel, chat_id)
        )
    """),
)

NEW_TABLE_INDEXES = (
    "CREATE INDEX IF NOT EXISTS ix_project_threads_root "
    "ON project_threads (channel, chat_id, root_ts)",
)


def _exec(sql: str):
    return op.get_bind().exec_driver_sql(sql)


def _retry(sql: str, attempts: int = 5) -> None:
    last = None
    for i in range(attempts):
        try:
            _exec(sql)
            return
        except Exception as e:  # lock_timeout -> back off and retry
            last = e
            print(f"[106] retry {i + 1}/{attempts} after: {str(e)[:160]}", flush=True)
            time.sleep(1.5 * (i + 1))
    raise last  # type: ignore[misc]


def upgrade() -> None:
    with op.get_context().autocommit_block():
        _exec(f"SET lock_timeout = '{_LOCK_TIMEOUT}'")
        for _name, ddl in NEW_TABLES:
            _retry(ddl)
        for ddl in NEW_TABLE_INDEXES:
            _retry(ddl)
        _exec("RESET lock_timeout")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        _exec(f"SET lock_timeout = '{_LOCK_TIMEOUT}'")
        for name, _ddl in reversed(NEW_TABLES):
            _retry(f"DROP TABLE IF EXISTS {name}")
        _exec("RESET lock_timeout")
