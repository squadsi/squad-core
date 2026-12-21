"""costs: promote stage to a real column + add latency_ms

Today (2026-05-17) the cost overview showed 44% of fleet LLM spend in
the `unknown` stage bucket. Root cause was missed `cost.context.scope`
in 3 direct-litellm call sites (fixed in commit 6b59d65). But the
schema itself has two related friction points the founder called out:

  1. `stage` is stored in metadata->>'stage' (JSONB path). Every
     `GROUP BY stage` query in admin views uses
     `COALESCE(metadata->>'stage', '?')` — no index, no constraint.
     Easy for new code to forget the metadata key and silently land
     in `(untagged)`.

  2. `latency_ms` is NOT STORED at all. LiteLLM's hook receives
     start_time + end_time as parameters but the meter discards them.
     We can't answer "which stage has the slowest LLM calls", "is
     model X faster than model Y today", or "did latency degrade after
     the last deploy" without leaving the DB.

This migration:
  - Adds `stage TEXT` (top-level, indexed alongside ts)
  - Adds `latency_ms INTEGER`
  - Backfills `stage` from existing metadata->>'stage' so historical
    rows aren't lost in the cutover
  - Leaves metadata->>'stage' alone — admin views can be migrated to
    read from the column in a follow-up; both paths coexist meanwhile

Idempotent: re-running is safe (IF NOT EXISTS on column adds + index).
Backfill UPDATE only touches rows where stage column is NULL.
"""
from __future__ import annotations

from sqlalchemy import text

from alembic import op

# revision identifiers, used by Alembic.
revision = "046"
down_revision = "045"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()

    # Add columns (Postgres-native IF NOT EXISTS so this is rerunnable).
    bind.execute(text("ALTER TABLE costs ADD COLUMN IF NOT EXISTS stage TEXT"))
    bind.execute(text("ALTER TABLE costs ADD COLUMN IF NOT EXISTS latency_ms INTEGER"))

    # Index for the dominant query shape: GROUP BY stage in a time window.
    bind.execute(text(
        "CREATE INDEX IF NOT EXISTS ix_costs_stage_ts ON costs(stage, ts)"
    ))

    # Backfill stage from the existing JSONB metadata path so admin views
    # don't lose historical attribution the moment they start reading the
    # new column. Bounded — only rows where the column is NULL get touched.
    # Safe to interrupt: re-running picks up where it left off.
    bind.execute(text("""
        UPDATE costs
           SET stage = metadata->>'stage'
         WHERE stage IS NULL
           AND metadata ? 'stage'
    """))


def downgrade() -> None:
    bind = op.get_bind()
    bind.execute(text("DROP INDEX IF EXISTS ix_costs_stage_ts"))
    bind.execute(text("ALTER TABLE costs DROP COLUMN IF EXISTS latency_ms"))
    bind.execute(text("ALTER TABLE costs DROP COLUMN IF EXISTS stage"))
