"""109_pr_triage — the stale-PR triage state (additive, empty) — 2026-11-01.

Owner ask 2026-11-01 (Alex): Squad itself handles its stray / stale PRs
(initiatives/pr_triage.py). Two new, empty tables:

  pr_triage_items  one row per Squad PR the owner decided on: closed (Squad
                   closed it with a comment; the branch stays), closing (the
                   close is in flight), snoozed (📌 — not asked again until
                   snooze_until, 30 days), converted (🔁 a new request).
  pr_triage_cards  every triage card sent: weekly (≤ 1 per person per 7 days),
                   project_end (once per terminated project: scope
                   'project:<id>'), on_demand (/prs).

Lock safety: CREATE TABLE IF NOT EXISTS on new, empty tables; no FKs to hot
tables (tenant enforced in code); lock_timeout 3s + retries in an autocommit
block. Downgrade drops both tables (only triage bookkeeping is lost).

Revision ID: 109
Revises: 108
"""
import time

from alembic import op

revision = "109"
down_revision = "108"
branch_labels = None
depends_on = None

_LOCK_TIMEOUT = "3s"

NEW_TABLES = (
    ("pr_triage_items", """
        CREATE TABLE IF NOT EXISTS pr_triage_items (
            id            BIGSERIAL PRIMARY KEY,
            tenant_id     TEXT NOT NULL CHECK (tenant_id <> ''),
            pr_url        TEXT NOT NULL CHECK (pr_url <> ''),
            repo          TEXT NOT NULL DEFAULT '',
            number        INTEGER NOT NULL DEFAULT 0,
            state         TEXT NOT NULL CHECK (state IN ('closing', 'closed', 'snoozed',
                                                         'converted')),
            snooze_until  TIMESTAMPTZ,
            decided_by    TEXT,
            decided_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
            action_id     TEXT,
            created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
            UNIQUE (tenant_id, pr_url)
        )
    """),
    ("pr_triage_cards", """
        CREATE TABLE IF NOT EXISTS pr_triage_cards (
            id          BIGSERIAL PRIMARY KEY,
            tenant_id   TEXT NOT NULL CHECK (tenant_id <> ''),
            user_id     TEXT NOT NULL,
            action_id   TEXT,
            trigger     TEXT NOT NULL CHECK (trigger IN ('weekly', 'project_end', 'on_demand')),
            scope       TEXT,
            pr_urls     JSONB NOT NULL DEFAULT '[]'::jsonb,
            channel     TEXT,
            sent_at     TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """),
)

NEW_TABLE_INDEXES = (
    "CREATE INDEX IF NOT EXISTS ix_pr_triage_cards_user "
    "ON pr_triage_cards (tenant_id, user_id, trigger, sent_at)",
    "CREATE INDEX IF NOT EXISTS ix_pr_triage_cards_scope "
    "ON pr_triage_cards (tenant_id, scope)",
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
            print(f"[109] retry {i + 1}/{attempts} after: {str(e)[:160]}", flush=True)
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
