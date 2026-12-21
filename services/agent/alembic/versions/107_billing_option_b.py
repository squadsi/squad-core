"""107_billing_option_b — Option B pricing: PR ledger, packs, spend caps, Free plan.

Owner approval 2026-10-30 22:05 UTC (Alex): fix billing + Option B pricing.

Additive DDL (new tables, ADD COLUMN IF NOT EXISTS with constant defaults —
metadata-only on PG 11+), plus ONE data step:

  * every tenant that is not internal/enterprise moves to the Free plan with
    its one-time free PRs set to 3 (owner: "existing non-paying signups get Free
    with their remaining trial = 3, don't retro-charge"). The previous
    tenants.plan / subscriptions.plan / trial counter are copied to
    billing_optb_backup first so downgrade() restores them exactly.

Tables
  billing_reservations   one row per build (spec / legacy task): size, PRs, the
                         split by source (included/pack/free/overage), status
                         held → settled | released. UNIQUE (tenant_id, scope_key)
                         = one charge per build, however often a step replays.
  spend_caps             Team+ monthly PR caps per member / per Project
  credit_pack_purchases  PR packs bought (UNIQUE Stripe Checkout session id)
  trial_claims           free-PR dedupe keys (GitHub account / repo / domain)
  billing_reconcile_runs daily "PRs opened vs billed" check results
  billing_optb_backup    pre-migration plan snapshot (for downgrade)

Columns
  subscriptions: billing_interval, pack_prs, overage_prs, no_pr_runs,
                 extra_seats, cancel_at_period_end, usage_subscription_id
  fix_events:    spec_id, credits, size, sources, plan, meter_status,
                 meter_identifier  (+ UNIQUE index on pr_url — 0 rows today)

Lock safety: lock_timeout 3s + retries in an autocommit block (pattern of 106).

Revision ID: 107
Revises: 106
"""
import time

from alembic import op

revision = "107"
down_revision = "106"
branch_labels = None
depends_on = None

_LOCK_TIMEOUT = "3s"

NEW_TABLES = (
    ("billing_reservations", """
        CREATE TABLE IF NOT EXISTS billing_reservations (
            id             BIGSERIAL PRIMARY KEY,
            tenant_id      TEXT NOT NULL CHECK (tenant_id <> ''),
            scope_key      TEXT NOT NULL CHECK (scope_key <> ''),
            scope          TEXT NOT NULL DEFAULT 'spec' CHECK (scope IN ('spec', 'task')),
            size           TEXT NOT NULL DEFAULT 'S' CHECK (size IN ('S', 'M', 'L')),
            prs            INTEGER NOT NULL DEFAULT 1 CHECK (prs >= 0),
            from_included  INTEGER NOT NULL DEFAULT 0,
            from_pack      INTEGER NOT NULL DEFAULT 0,
            from_free      INTEGER NOT NULL DEFAULT 0,
            from_overage   INTEGER NOT NULL DEFAULT 0,
            plan           TEXT NOT NULL DEFAULT 'free',
            period_start   TIMESTAMPTZ,
            status         TEXT NOT NULL DEFAULT 'held'
                           CHECK (status IN ('held', 'settled', 'released')),
            requester      TEXT,
            project_id     TEXT,
            initiative_id  TEXT,
            pr_url         TEXT,
            release_reason TEXT,
            created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
            settled_at     TIMESTAMPTZ,
            released_at    TIMESTAMPTZ,
            UNIQUE (tenant_id, scope_key)
        )
    """),
    ("spend_caps", """
        CREATE TABLE IF NOT EXISTS spend_caps (
            tenant_id    TEXT NOT NULL CHECK (tenant_id <> ''),
            scope        TEXT NOT NULL CHECK (scope IN ('member', 'project')),
            subject_id   TEXT NOT NULL CHECK (subject_id <> ''),
            monthly_prs  INTEGER NOT NULL CHECK (monthly_prs >= 0),
            updated_by   TEXT,
            updated_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, scope, subject_id)
        )
    """),
    ("credit_pack_purchases", """
        CREATE TABLE IF NOT EXISTS credit_pack_purchases (
            id                       BIGSERIAL PRIMARY KEY,
            tenant_id                TEXT NOT NULL CHECK (tenant_id <> ''),
            stripe_session_id        TEXT NOT NULL UNIQUE,
            stripe_payment_intent_id TEXT,
            pack_key                 TEXT NOT NULL,
            prs                      INTEGER NOT NULL CHECK (prs > 0),
            amount_usd               NUMERIC(10, 2),
            livemode                 BOOLEAN,
            status                   TEXT NOT NULL DEFAULT 'paid'
                                     CHECK (status IN ('paid', 'refunded')),
            created_at               TIMESTAMPTZ NOT NULL DEFAULT now(),
            refunded_at              TIMESTAMPTZ
        )
    """),
    ("trial_claims", """
        CREATE TABLE IF NOT EXISTS trial_claims (
            claim_key   TEXT PRIMARY KEY,
            tenant_id   TEXT NOT NULL,
            created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """),
    ("billing_reconcile_runs", """
        CREATE TABLE IF NOT EXISTS billing_reconcile_runs (
            id            BIGSERIAL PRIMARY KEY,
            ran_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
            window_start  TIMESTAMPTZ NOT NULL,
            window_end    TIMESTAMPTZ NOT NULL,
            prs_opened    INTEGER NOT NULL DEFAULT 0,
            billed        INTEGER NOT NULL DEFAULT 0,
            missing       INTEGER NOT NULL DEFAULT 0,
            details       JSONB
        )
    """),
    ("billing_optb_backup", """
        CREATE TABLE IF NOT EXISTS billing_optb_backup (
            tenant_id      TEXT PRIMARY KEY,
            tenant_plan    TEXT,
            sub_exists     BOOLEAN NOT NULL,
            sub_plan       TEXT,
            sub_trial      INTEGER,
            sub_status     TEXT,
            backed_up_at   TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """),
)

NEW_COLUMNS = (
    "ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS billing_interval TEXT",
    "ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS pack_prs INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS overage_prs INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS no_pr_runs INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS extra_seats INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS cancel_at_period_end BOOLEAN NOT NULL DEFAULT FALSE",
    "ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS usage_subscription_id TEXT",
    "ALTER TABLE fix_events ADD COLUMN IF NOT EXISTS spec_id TEXT",
    "ALTER TABLE fix_events ADD COLUMN IF NOT EXISTS credits INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE fix_events ADD COLUMN IF NOT EXISTS size TEXT",
    "ALTER TABLE fix_events ADD COLUMN IF NOT EXISTS sources JSONB",
    "ALTER TABLE fix_events ADD COLUMN IF NOT EXISTS plan TEXT",
    "ALTER TABLE fix_events ADD COLUMN IF NOT EXISTS meter_status TEXT NOT NULL DEFAULT 'none'",
    "ALTER TABLE fix_events ADD COLUMN IF NOT EXISTS meter_identifier TEXT",
)

NEW_INDEXES = (
    "CREATE INDEX IF NOT EXISTS ix_billing_reservations_held "
    "ON billing_reservations (tenant_id, status) WHERE status = 'held'",
    "CREATE INDEX IF NOT EXISTS ix_billing_reservations_created "
    "ON billing_reservations (tenant_id, created_at)",
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_fix_events_pr_url ON fix_events (pr_url)",
    "CREATE INDEX IF NOT EXISTS ix_fix_events_spec ON fix_events (spec_id)",
    "CREATE INDEX IF NOT EXISTS ix_fix_events_meter_pending "
    "ON fix_events (meter_status) WHERE meter_status = 'pending'",
)

# Option B data step (owner rule): non-internal / non-enterprise tenants → Free
# with exactly 3 one-time PRs. Backup first (idempotent: ON CONFLICT keeps the
# FIRST snapshot so a re-run can never overwrite the real pre-migration state).
DATA_BACKUP = """
    INSERT INTO billing_optb_backup (tenant_id, tenant_plan, sub_exists, sub_plan, sub_trial, sub_status)
    SELECT t.id, t.plan, (s.tenant_id IS NOT NULL), s.plan, s.trial_builds_remaining, s.status
    FROM tenants t LEFT JOIN subscriptions s ON s.tenant_id = t.id
    ON CONFLICT (tenant_id) DO NOTHING
"""
_KEEP = "('internal', 'enterprise')"
DATA_TENANTS = f"""
    UPDATE tenants SET plan = 'free'
    WHERE COALESCE(plan, '') NOT IN {_KEEP}
      AND id NOT IN (SELECT tenant_id FROM subscriptions
                     WHERE plan IN {_KEEP} OR stripe_subscription_id IS NOT NULL)
"""
DATA_SUBS_UPDATE = f"""
    UPDATE subscriptions SET plan = 'free', fixes_included = 0, fixes_used = 0,
        overage_price_usd = 0, is_retainer = FALSE, status = 'active',
        trial_builds_remaining = 3, updated_at = now()
    WHERE plan NOT IN {_KEEP} AND stripe_subscription_id IS NULL
"""
DATA_SUBS_INSERT = f"""
    INSERT INTO subscriptions (tenant_id, plan, fixes_included, fixes_used, overage_price_usd,
        is_retainer, period_start, status, card_on_file, trial_builds_remaining)
    SELECT t.id, 'free', 0, 0, 0, FALSE, date_trunc('month', now()), 'active', FALSE, 3
    FROM tenants t
    WHERE COALESCE(t.plan, '') NOT IN {_KEEP}
      AND NOT EXISTS (SELECT 1 FROM subscriptions s WHERE s.tenant_id = t.id)
"""
DATA_RESTORE = (
    "UPDATE tenants t SET plan = b.tenant_plan FROM billing_optb_backup b WHERE b.tenant_id = t.id",
    "UPDATE subscriptions s SET plan = b.sub_plan, trial_builds_remaining = b.sub_trial, "
    "status = b.sub_status FROM billing_optb_backup b WHERE b.tenant_id = s.tenant_id AND b.sub_exists",
    "DELETE FROM subscriptions s USING billing_optb_backup b "
    "WHERE b.tenant_id = s.tenant_id AND NOT b.sub_exists",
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
            print(f"[107] retry {i + 1}/{attempts} after: {str(e)[:160]}", flush=True)
            time.sleep(1.5 * (i + 1))
    raise last  # type: ignore[misc]


def upgrade() -> None:
    with op.get_context().autocommit_block():
        _exec(f"SET lock_timeout = '{_LOCK_TIMEOUT}'")
        for _name, ddl in NEW_TABLES:
            _retry(ddl)
        for ddl in NEW_COLUMNS:
            _retry(ddl)
        for ddl in NEW_INDEXES:
            _retry(ddl)
        _retry(DATA_BACKUP)
        _retry(DATA_TENANTS)
        _retry(DATA_SUBS_UPDATE)
        _retry(DATA_SUBS_INSERT)
        _exec("RESET lock_timeout")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        _exec(f"SET lock_timeout = '{_LOCK_TIMEOUT}'")
        for sql in DATA_RESTORE:
            _retry(sql)
        _retry("DROP INDEX IF EXISTS ux_fix_events_pr_url")
        _retry("DROP INDEX IF EXISTS ix_fix_events_spec")
        _retry("DROP INDEX IF EXISTS ix_fix_events_meter_pending")
        for ddl in reversed(NEW_COLUMNS):
            table, col = ddl.split(" ADD COLUMN IF NOT EXISTS ")[0].split()[-1], \
                ddl.split(" ADD COLUMN IF NOT EXISTS ")[1].split()[0]
            _retry(f"ALTER TABLE {table} DROP COLUMN IF EXISTS {col}")
        for name, _ddl in reversed(NEW_TABLES):
            _retry(f"DROP TABLE IF EXISTS {name}")
        _exec("RESET lock_timeout")
