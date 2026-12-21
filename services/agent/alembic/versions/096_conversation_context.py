"""096_conversation_context — CHAT-UX P0: shared chat memory (additive, empty).

~/projects/Squadcode-review/CHAT-UX-PLAN.md §2.7. One row per (tenant_id,
user_id) — the SquadCode user, NEVER a phone (2026-05-11 cross-tenant
incident: a person's Slack in tenant B must never see tenant A context).
Shared across Slack / WhatsApp / Telegram: current project, pending
"Change → free text" input, the numbered-reply map, last channel (cards go
to the last-used channel), reply language. Spec/task sessions stay per
channel (unchanged).

Lock safety: one CREATE TABLE IF NOT EXISTS on a new, empty table; no FKs to
hot tables (tenant/user enforced in code); lock_timeout 3s + retries in an
autocommit block. Nothing writes it until P1+ (SQ_CHAT_* flags).

Revision ID: 096
Revises: 095
"""
import time

from alembic import op

revision = "096"
down_revision = "095"
branch_labels = None
depends_on = None

_LOCK_TIMEOUT = "3s"

NEW_TABLES = (
    ("conversation_context", """
        CREATE TABLE IF NOT EXISTS conversation_context (
            tenant_id           TEXT NOT NULL CHECK (tenant_id <> ''),
            user_id             TEXT NOT NULL CHECK (user_id <> ''),
            current_project_id  TEXT,
            pending_input       JSONB,
            numbered_map        JSONB,
            last_channel        TEXT,
            last_chat           TEXT,
            last_seen_at        TIMESTAMPTZ,
            lang                TEXT,
            created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, user_id)
        )
    """),
)

NEW_TABLE_INDEXES = (
    "CREATE INDEX IF NOT EXISTS ix_conversation_context_project "
    "ON conversation_context (tenant_id, current_project_id) "
    "WHERE current_project_id IS NOT NULL",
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
            print(f"[096] retry {i + 1}/{attempts} after: {str(e)[:160]}", flush=True)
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
