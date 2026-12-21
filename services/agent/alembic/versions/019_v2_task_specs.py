"""019_v2_task_specs — Task specifications table for engine v2

Stores the spec document for each task: project entries with analysis/plan,
approval state, and the todo list that drives execution.

Revision ID: 019
Revises: 018
"""
from alembic import op

revision = "019"
down_revision = "018"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    CREATE TABLE IF NOT EXISTS v2_task_specs (
        id               TEXT PRIMARY KEY,
        session_id       TEXT NOT NULL,
        workspace_id     TEXT DEFAULT '',
        tenant_id        TEXT DEFAULT '',
        task_text        TEXT DEFAULT '',
        projects         JSONB DEFAULT '[]'::jsonb,
        todo_items       JSONB DEFAULT '[]'::jsonb,
        full_spec        TEXT DEFAULT '',
        approval_state   TEXT DEFAULT 'pending',
        cost_summary     JSONB DEFAULT '{}'::jsonb,
        created_at       TIMESTAMPTZ DEFAULT NOW(),
        updated_at       TIMESTAMPTZ DEFAULT NOW(),
        completed_at     TIMESTAMPTZ
    );
    CREATE INDEX IF NOT EXISTS idx_v2_task_specs_session ON v2_task_specs(session_id);
    CREATE INDEX IF NOT EXISTS idx_v2_task_specs_tenant ON v2_task_specs(tenant_id);
    CREATE INDEX IF NOT EXISTS idx_v2_task_specs_created ON v2_task_specs(created_at);
    """)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS v2_task_specs CASCADE")
