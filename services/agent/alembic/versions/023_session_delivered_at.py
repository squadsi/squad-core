"""023_session_delivered_at — add delivered_at to v2_sessions

Problem from 2026-04-15 incident: session 2aee6888 reached
pending_analysis_approval with a valid context_summary in the DB, but
a concurrent container restart killed the fire-and-forget
`_safe_background` task that was chunk-sending the analysis to the
user's Slack thread. The session was left in an "interactive" state
that the recovery watchdog correctly ignored ("user is waiting for
input"), but NO user-facing message was ever delivered. The user saw
nothing in Slack and reported "stuck."

Fix: a nullable delivered_at timestamp tracks whether the user-facing
message for the CURRENT pending_*_approval state has been delivered.

  - delivered_at IS NULL  → analysis stored but never sent; replay on
                            next startup / recovery sweep
  - delivered_at IS NOT NULL → user has seen the payload; session is
                               legitimately waiting on their reply

Orchestrator write pattern:

    session_manager.update(sid, state="pending_analysis_approval",
                           context_summary=...,
                           delivered_at=None)       # clear on state entry
    await _send_analysis_result(...)
    session_manager.update(sid, delivered_at=utcnow())

A crash between the two updates leaves delivered_at NULL, so the
recovery agent replays on next boot. If the first send partially
delivered chunks to Slack, the replay re-sends all chunks — user
may see duplicates, which is strictly better than silence.

Revision ID: 023
Revises: 022
"""
from alembic import op

revision = "023"
down_revision = "022"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE v2_sessions ADD COLUMN IF NOT EXISTS delivered_at TIMESTAMPTZ"
    )
    # Partial index for the exact query the recovery sweep runs:
    #   WHERE state IN (pending_*_approval, ...) AND delivered_at IS NULL
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_v2_sessions_undelivered "
        "ON v2_sessions(state, updated_at) WHERE delivered_at IS NULL"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_v2_sessions_undelivered")
    op.execute("ALTER TABLE v2_sessions DROP COLUMN IF EXISTS delivered_at")
