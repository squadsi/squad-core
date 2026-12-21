"""095_chat_identities_actions — CHAT-UX P0 schema (additive, empty tables).

~/projects/Squadcode-review/CHAT-UX-PLAN.md §2.4, §2.8, §2.10. One chat UX on
Slack / WhatsApp / Telegram needs three new tables:

  * channel_identities — (channel, scope, external_id) → SquadCode (tenant,
                         user). The generic replacement for the Telegram JSON
                         store (whatsapp/src/channel-store.js); scope = Slack
                         team id | Telegram bot id | WA business number | ''.
                         One row per tenant (a person can be in several).
  * ui_actions         — one row per decision card (buttons). The id is the
                         unguessable callback handle (`sqa:<id>:<key>`);
                         state open → used | expired | superseded; deliveries
                         lists every channel copy so all can be closed.
  * link_tokens        — single-use account-link tokens / codes; only a hash
                         is stored, with TTL and attempt counter.

Lock safety: CREATE TABLE / CREATE INDEX IF NOT EXISTS on NEW, EMPTY tables
only — no existing (hot) table is altered or referenced. No foreign keys to
users / tenants on purpose: an FK takes a SHARE ROW EXCLUSIVE lock on the
referenced hot table and couples deletes to these tables; tenant/user ids are
enforced in code (chat/ + commands/auth.py). Every statement runs under
lock_timeout 3s with retries in an autocommit block. Nothing writes these
tables yet (P1+ behind SQ_CHAT_* flags); commands/auth.py reads
channel_identities and falls back when it is empty or missing.

Revision ID: 095
Revises: 094
"""
import time

from alembic import op

revision = "095"
down_revision = "094"
branch_labels = None
depends_on = None

_LOCK_TIMEOUT = "3s"

CHANNELS = ("slack", "telegram", "whatsapp", "email")
VERIFIED_VIA = ("otp_whatsapp", "deeplink", "email_code", "admin", "slack_oauth", "backfill")
IDENTITY_STATUSES = ("active", "revoked", "blocked")
ACTION_STATES = ("open", "used", "expired", "superseded")
LINK_PURPOSES = ("link_deeplink", "link_code")


def _in(values) -> str:
    return ", ".join(f"'{v}'" for v in values)


NEW_TABLES = (
    ("channel_identities", f"""
        CREATE TABLE IF NOT EXISTS channel_identities (
            id            BIGSERIAL PRIMARY KEY,
            tenant_id     TEXT NOT NULL CHECK (tenant_id <> ''),
            user_id       TEXT NOT NULL CHECK (user_id <> ''),
            channel       TEXT NOT NULL CHECK (channel IN ({_in(CHANNELS)})),
            scope         TEXT NOT NULL DEFAULT '',
            external_id   TEXT NOT NULL CHECK (external_id <> ''),
            display       TEXT,
            verified_via  TEXT NOT NULL CHECK (verified_via IN ({_in(VERIFIED_VIA)})),
            verified_at   TIMESTAMPTZ,
            status        TEXT NOT NULL DEFAULT 'active'
                            CHECK (status IN ({_in(IDENTITY_STATUSES)})),
            last_seen_at  TIMESTAMPTZ,
            created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT uq_channel_identities UNIQUE (channel, scope, external_id, tenant_id)
        )
    """),
    ("ui_actions", f"""
        CREATE TABLE IF NOT EXISTS ui_actions (
            id               TEXT PRIMARY KEY CHECK (length(id) BETWEEN 8 AND 32),
            tenant_id        TEXT NOT NULL CHECK (tenant_id <> ''),
            actor_user_id    TEXT,
            kind             TEXT NOT NULL,
            initiative_id    TEXT,
            decision_id      BIGINT,
            subject_json     JSONB,
            options_json     JSONB NOT NULL DEFAULT '[]'::jsonb,
            state            TEXT NOT NULL DEFAULT 'open'
                               CHECK (state IN ({_in(ACTION_STATES)})),
            used_by          TEXT,
            used_option      TEXT,
            used_at          TIMESTAMPTZ,
            used_channel     TEXT,
            deliveries_json  JSONB NOT NULL DEFAULT '[]'::jsonb,
            expires_at       TIMESTAMPTZ NOT NULL,
            created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """),
    ("link_tokens", f"""
        CREATE TABLE IF NOT EXISTS link_tokens (
            id           BIGSERIAL PRIMARY KEY,
            token_hash   TEXT NOT NULL UNIQUE CHECK (length(token_hash) >= 32),
            purpose      TEXT NOT NULL CHECK (purpose IN ({_in(LINK_PURPOSES)})),
            tenant_id    TEXT NOT NULL CHECK (tenant_id <> ''),
            user_id      TEXT NOT NULL CHECK (user_id <> ''),
            channel      TEXT NOT NULL CHECK (channel IN ({_in(CHANNELS)})),
            scope        TEXT NOT NULL DEFAULT '',
            attempts     INTEGER NOT NULL DEFAULT 0,
            expires_at   TIMESTAMPTZ NOT NULL,
            used_at      TIMESTAMPTZ,
            created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """),
)

NEW_TABLE_INDEXES = (
    "CREATE INDEX IF NOT EXISTS ix_channel_identities_user "
    "ON channel_identities (tenant_id, user_id)",
    "CREATE INDEX IF NOT EXISTS ix_channel_identities_lookup "
    "ON channel_identities (channel, scope, external_id) WHERE status = 'active'",
    "CREATE INDEX IF NOT EXISTS ix_ui_actions_decision "
    "ON ui_actions (tenant_id, decision_id) WHERE state = 'open'",
    "CREATE INDEX IF NOT EXISTS ix_ui_actions_actor "
    "ON ui_actions (tenant_id, actor_user_id) WHERE state = 'open'",
    "CREATE INDEX IF NOT EXISTS ix_ui_actions_expiry "
    "ON ui_actions (expires_at) WHERE state = 'open'",
    "CREATE INDEX IF NOT EXISTS ix_link_tokens_user "
    "ON link_tokens (tenant_id, user_id, created_at)",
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
            print(f"[095] retry {i + 1}/{attempts} after: {str(e)[:160]}", flush=True)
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
