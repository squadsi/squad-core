"""097_telegram_bots_chats — CHAT-UX P4/P5: Telegram v2 (additive).

~/projects/Squadcode-review/CHAT-UX-PLAN.md §2.9, §2.10.

  * telegram_bots     — one row per bot (the public @Squadcode_bot = 'tg_public',
                        tenant_id NULL; P6 customer bots = more rows with
                        tenant_id). Token + webhook secret encrypted at rest
                        (security/secret_box, same as other integration
                        secrets); bot_key = the opaque webhook path segment.
  * telegram_chats    — group binding: (bot_id, chat_id) -> exactly ONE tenant,
                        bound by a workspace admin with /connect.
  * telegram_updates  — update_id dedupe + durable inbox (PK bot_id, update_id):
                        the webhook inserts, answers 200, processes; a restart
                        replays rows that were claimed but never processed.
  * link_tokens       — + external_id / meta (email-code fallback: the code is
                        bound to the requesting Telegram account; meta keeps the
                        origin chat for the confirmation message). link_tokens
                        is a P0 table nothing wrote before P5 (cold, empty):
                        ADD COLUMN without default is metadata-only.

Lock safety: CREATE TABLE / INDEX IF NOT EXISTS on new tables, ADD COLUMN IF
NOT EXISTS (nullable, no default) on the cold link_tokens; no FKs to hot
tables; lock_timeout 3s + retries in an autocommit block.

Revision ID: 097
Revises: 096
"""
import time

from alembic import op

revision = "097"
down_revision = "096"
branch_labels = None
depends_on = None

_LOCK_TIMEOUT = "3s"

BOT_STATUSES = ("active", "disabled")
CHAT_STATUSES = ("active", "unbound", "migrated", "left")


def _in(values) -> str:
    return ", ".join(f"'{v}'" for v in values)


NEW_TABLES = (
    ("telegram_bots", f"""
        CREATE TABLE IF NOT EXISTS telegram_bots (
            id                  TEXT PRIMARY KEY CHECK (id <> ''),
            tenant_id           TEXT,
            username            TEXT,
            bot_user_id         BIGINT,
            token_enc           TEXT NOT NULL,
            token_sha           TEXT NOT NULL,
            bot_key             TEXT NOT NULL UNIQUE CHECK (length(bot_key) >= 16),
            webhook_secret_enc  TEXT NOT NULL,
            status              TEXT NOT NULL DEFAULT 'active'
                                  CHECK (status IN ({_in(BOT_STATUSES)})),
            webhook_url         TEXT,
            webhook_set_at      TIMESTAMPTZ,
            commands_set_at     TIMESTAMPTZ,
            created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """),
    ("telegram_chats", f"""
        CREATE TABLE IF NOT EXISTS telegram_chats (
            bot_id        TEXT NOT NULL,
            chat_id       BIGINT NOT NULL,
            tenant_id     TEXT NOT NULL CHECK (tenant_id <> ''),
            chat_type     TEXT,
            title         TEXT,
            bound_by      TEXT,
            bound_at      TIMESTAMPTZ,
            status        TEXT NOT NULL DEFAULT 'active'
                            CHECK (status IN ({_in(CHAT_STATUSES)})),
            migrated_to   BIGINT,
            created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (bot_id, chat_id)
        )
    """),
    ("telegram_updates", """
        CREATE TABLE IF NOT EXISTS telegram_updates (
            bot_id        TEXT NOT NULL,
            update_id     BIGINT NOT NULL,
            kind          TEXT,
            payload       JSONB,
            received_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
            claimed_at    TIMESTAMPTZ,
            processed_at  TIMESTAMPTZ,
            attempts      INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (bot_id, update_id)
        )
    """),
)

ALTERS = (
    "ALTER TABLE link_tokens ADD COLUMN IF NOT EXISTS external_id TEXT",
    "ALTER TABLE link_tokens ADD COLUMN IF NOT EXISTS meta JSONB",
)

NEW_TABLE_INDEXES = (
    "CREATE INDEX IF NOT EXISTS ix_telegram_chats_tenant ON telegram_chats (tenant_id) "
    "WHERE status = 'active'",
    "CREATE INDEX IF NOT EXISTS ix_telegram_updates_pending ON telegram_updates (received_at) "
    "WHERE processed_at IS NULL",
    "CREATE INDEX IF NOT EXISTS ix_link_tokens_external ON link_tokens (external_id, created_at) "
    "WHERE external_id IS NOT NULL",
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
            print(f"[097] retry {i + 1}/{attempts} after: {str(e)[:160]}", flush=True)
            time.sleep(1.5 * (i + 1))
    raise last  # type: ignore[misc]


def upgrade() -> None:
    with op.get_context().autocommit_block():
        _exec(f"SET lock_timeout = '{_LOCK_TIMEOUT}'")
        for _name, ddl in NEW_TABLES:
            _retry(ddl)
        for ddl in ALTERS:
            _retry(ddl)
        for ddl in NEW_TABLE_INDEXES:
            _retry(ddl)
        _exec("RESET lock_timeout")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        _exec(f"SET lock_timeout = '{_LOCK_TIMEOUT}'")
        _retry("DROP INDEX IF EXISTS ix_link_tokens_external")
        _retry("ALTER TABLE link_tokens DROP COLUMN IF EXISTS meta")
        _retry("ALTER TABLE link_tokens DROP COLUMN IF EXISTS external_id")
        for name, _ddl in reversed(NEW_TABLES):
            _retry(f"DROP TABLE IF EXISTS {name}")
        _exec("RESET lock_timeout")
