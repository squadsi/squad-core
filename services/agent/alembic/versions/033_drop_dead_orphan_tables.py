"""033_drop_dead_orphan_tables — Phase B v1 of the schema cleanup

Drops tables that have ZERO references in live code AND zero rows in
production. These are confirmed-dead leftovers from old experiments
that never materialised.

  quality_sessions — defined in 001_initial_schema.py, never written
                     or read by anything. Possibly intended for a
                     quality-tracking system that was scoped down to
                     `quality_events` (active) + replaced.
  task_runs        — billing experiment (migration 002_add_billing_tables)
                     for per-tenant usage caps. Never wired to a code
                     path; superseded by `costs` (migration 031).

What this migration does NOT touch
----------------------------------
Other empty tables (workflow_tasks, knowledge_*, lifecycle_*, etc.)
look orphan but are reachable from live modules — dropping them
without a code refactor would crash the agent. Those need a
follow-up that deletes the dead modules first.

Reversible: downgrade re-creates the tables with their original
schemas (empty). Note that re-creating leaves them rowless because
no historical data remains anywhere.

Revision ID: 033
Revises: 032
"""
from alembic import op

revision = "033"
down_revision = "032"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("DROP TABLE IF EXISTS quality_sessions CASCADE")
    op.execute("DROP TABLE IF EXISTS task_runs CASCADE")


def downgrade() -> None:
    # quality_sessions — schema from 001_initial_schema.py
    op.execute("""
        CREATE TABLE IF NOT EXISTS quality_sessions (
            id              TEXT PRIMARY KEY,
            tenant_id       TEXT,
            project_id      TEXT,
            session_id      TEXT,
            phone           TEXT,
            kind            TEXT,
            ok              BOOLEAN,
            metadata        JSONB,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS idx_quality_sessions_tenant ON quality_sessions(tenant_id)")
    op.execute("CREATE INDEX IF NOT EXISTS idx_quality_sessions_project ON quality_sessions(project_id)")

    # task_runs — schema from 002_add_billing_tables.py
    op.execute("""
        CREATE TABLE IF NOT EXISTS task_runs (
            id              SERIAL PRIMARY KEY,
            tenant_id       TEXT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
            request_id      TEXT,
            phone           TEXT,
            project_id      TEXT,
            cost_cents      INTEGER NOT NULL DEFAULT 0,
            tokens_in       INTEGER NOT NULL DEFAULT 0,
            tokens_out      INTEGER NOT NULL DEFAULT 0,
            status          TEXT NOT NULL DEFAULT 'completed',
            metadata        JSONB,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS idx_task_runs_tenant ON task_runs(tenant_id)")
    op.execute("CREATE INDEX IF NOT EXISTS idx_task_runs_tenant_period ON task_runs(tenant_id, created_at)")
