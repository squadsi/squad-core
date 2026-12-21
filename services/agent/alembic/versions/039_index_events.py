"""039_index_events — append-only event log for project indexing

Founder report 2026-05-11: clicked re-index, saw a loading bar for 5
seconds, then nothing — no error, no success message. Root cause was
twofold: the backend emits only 5 coarse progress checkpoints (5/30/50/95
% + complete), and the frontend treats any non-"indexing" status as
success and silently drops the bar.

This migration adds the table that backs the new live-tail UI:
every meaningful step during indexing writes one row here, so the
operator can see exactly where things stalled (token resolve, which
branch the clone tried, how many files were walked vs kept, atlas
extraction counts, etc.). Append-only, indexed on (project_id, ts) for
fast tail queries.

Retention: short — indexing events are operational diagnostics, not
audit. The status sweep prunes events older than
SQ_INDEX_EVENTS_RETENTION_DAYS (default 7) on its next pass.
"""
from alembic import op


revision = "039"
down_revision = "038"
branch_labels = None
depends_on = None


def upgrade():
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS index_events (
            id          BIGSERIAL PRIMARY KEY,
            project_id  TEXT NOT NULL,
            repo_name   TEXT,
            phase       TEXT NOT NULL,
            level       TEXT NOT NULL DEFAULT 'info',
            message     TEXT,
            details     JSONB,
            error       TEXT,
            ts          TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_index_events_project_ts "
        "ON index_events (project_id, ts DESC)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_index_events_repo_ts "
        "ON index_events (project_id, repo_name, ts DESC) "
        "WHERE repo_name IS NOT NULL"
    )


def downgrade():
    op.execute("DROP TABLE IF EXISTS index_events")
