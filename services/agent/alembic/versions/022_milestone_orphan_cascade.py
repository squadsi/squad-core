"""022_milestone_orphan_cascade — clean up milestones when parent bug/task is deleted

Problem from migration 021: milestones use a polymorphic parent
(parent_kind in {'bug', 'task'}, parent_id pointing to bugs.id or
tasks.id). Because the column is a plain TEXT and not a foreign key,
ON DELETE CASCADE on bugs/tasks does NOT remove their milestones.

Discovered during the api/entities.py smoke test on 2026-04-15:
the test_rollup_live.py cleanup ran `DELETE FROM features WHERE id=...`
which cascaded to user_stories → bugs (via real FKs), but left 3
milestone rows orphaned because nothing cleaned them up.

Fix: AFTER DELETE triggers on bugs and tasks that explicitly remove
matching milestones. Same effect as ON DELETE CASCADE without the
schema-level FK that polymorphic parents can't have.

Idempotent — drops the trigger first if it exists.

Revision ID: 022
Revises: 021
"""
from alembic import op

revision = "022"
down_revision = "021"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    CREATE OR REPLACE FUNCTION _cleanup_milestones_on_bug_delete() RETURNS TRIGGER AS $$
    BEGIN
        DELETE FROM milestones
        WHERE parent_kind = 'bug' AND parent_id = OLD.id;
        RETURN OLD;
    END;
    $$ LANGUAGE plpgsql;

    DROP TRIGGER IF EXISTS trg_cleanup_milestones_on_bug_delete ON bugs;
    CREATE TRIGGER trg_cleanup_milestones_on_bug_delete
        AFTER DELETE ON bugs
        FOR EACH ROW EXECUTE FUNCTION _cleanup_milestones_on_bug_delete();
    """)

    op.execute("""
    CREATE OR REPLACE FUNCTION _cleanup_milestones_on_task_delete() RETURNS TRIGGER AS $$
    BEGIN
        DELETE FROM milestones
        WHERE parent_kind = 'task' AND parent_id = OLD.id;
        RETURN OLD;
    END;
    $$ LANGUAGE plpgsql;

    DROP TRIGGER IF EXISTS trg_cleanup_milestones_on_task_delete ON tasks;
    CREATE TRIGGER trg_cleanup_milestones_on_task_delete
        AFTER DELETE ON tasks
        FOR EACH ROW EXECUTE FUNCTION _cleanup_milestones_on_task_delete();
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_cleanup_milestones_on_bug_delete ON bugs")
    op.execute("DROP TRIGGER IF EXISTS trg_cleanup_milestones_on_task_delete ON tasks")
    op.execute("DROP FUNCTION IF EXISTS _cleanup_milestones_on_bug_delete() CASCADE")
    op.execute("DROP FUNCTION IF EXISTS _cleanup_milestones_on_task_delete() CASCADE")
