"""032_auto_approve_session_timer — session-level auto-approve clock

Migration 031 set up the per-tenant config (auto_approve_default,
auto_approve_window_seconds, auto_approve_paused_until) and a
todos.auto_approve_armed_at column for per-todo gates.

What was missing: the SPEC-level gates (`spec_pending_approval`,
`spec_todos_pending_approval`, `spec_plans_pending_approval`,
`spec_awaiting_preview_approval`) need their own clock so the sweep
worker can fire `arm() → fire()` against an idle session that's
parked at the spec gate. Storing the clock on v2_sessions (instead
of specs) lets the same row hold the gate name + armed_at + the
target tenant_id, which we already have on v2_sessions.

Adds:
  v2_sessions.auto_approve_armed_at   TIMESTAMPTZ
  v2_sessions.auto_approve_gate       TEXT      — which gate state was armed
  v2_sessions.auto_approve_fired_at   TIMESTAMPTZ — bookkeeping for replay safety

Idempotent + reversible. No data migration; existing sessions land
with NULL armed_at and the sweep will simply skip them.

Revision ID: 032
Revises: 031
"""
from alembic import op

revision = "032"
down_revision = "031"
branch_labels = None
depends_on = None


def _add_col(table: str, col: str, type_sql: str) -> None:
    op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col} {type_sql}")


def _drop_col(table: str, col: str) -> None:
    op.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS {col}")


def upgrade() -> None:
    _add_col("v2_sessions", "auto_approve_armed_at", "TIMESTAMPTZ")
    _add_col("v2_sessions", "auto_approve_gate",     "TEXT")
    _add_col("v2_sessions", "auto_approve_fired_at", "TIMESTAMPTZ")

    # Sweep query needs to find ripe sessions cheaply. Partial index on
    # rows where the timer is set + not yet fired keeps the index small.
    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_v2_sessions_auto_approve_pending
        ON v2_sessions(auto_approve_armed_at)
        WHERE auto_approve_armed_at IS NOT NULL
          AND auto_approve_fired_at IS NULL
    """)


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_v2_sessions_auto_approve_pending")
    _drop_col("v2_sessions", "auto_approve_fired_at")
    _drop_col("v2_sessions", "auto_approve_gate")
    _drop_col("v2_sessions", "auto_approve_armed_at")
