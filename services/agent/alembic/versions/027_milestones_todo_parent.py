"""027_milestones_todo_parent — allow milestones to parent under a todo instead of bug/task

Phase B.1 of the spec-first cutover. Until now, every milestone row
required parent_kind IN ('bug','task') + a non-null parent_id. That
shape made sense in the V1/V2 world where features decomposed into
user_stories that decomposed into bugs/tasks that fanned out into
per-project milestones.

Spec flow has a simpler hierarchy: spec → todo → milestone. No
feature, no user_story, no intermediate bug. To make the existing
milestones table work without the feature/user_story scaffolding,
we drop the NOT NULL on (parent_kind, parent_id) and add a
constraint that a milestone must parent under EITHER a bug/task OR
a todo (via the todo_id column added in migration 026), but not
neither and not both.

Additive, IF NOT EXISTS patterns. Old rows (V1/V2 milestones with
parent_kind='bug' | 'task') are unaffected.

Revision ID: 027
Revises: 026
"""
from alembic import op

revision = "027"
down_revision = "026"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Allow NULLs on the legacy parent columns so a spec-flow
    # milestone can exist without a bug/task entity above it.
    op.execute("ALTER TABLE milestones ALTER COLUMN parent_kind DROP NOT NULL")
    op.execute("ALTER TABLE milestones ALTER COLUMN parent_id DROP NOT NULL")

    # Parent kind enum now tolerates NULL (for spec-flow rows).
    op.execute("ALTER TABLE milestones DROP CONSTRAINT IF EXISTS milestones_parent_kind_valid")
    op.execute("""
        ALTER TABLE milestones
        ADD CONSTRAINT milestones_parent_kind_valid
        CHECK (parent_kind IS NULL OR parent_kind IN ('bug', 'task'))
    """)

    # Structural constraint: every milestone belongs to exactly one
    # parent shape — legacy (bug/task) OR spec-flow (todo). Never
    # both, never neither. Prevents orphan milestones and stops
    # someone from sneaking a dual-parented row in that would break
    # rollup logic.
    op.execute("ALTER TABLE milestones DROP CONSTRAINT IF EXISTS milestones_parent_exactly_one")
    op.execute("""
        ALTER TABLE milestones
        ADD CONSTRAINT milestones_parent_exactly_one
        CHECK (
            (parent_kind IS NOT NULL
             AND parent_id IS NOT NULL
             AND todo_id IS NULL)
            OR
            (parent_kind IS NULL
             AND parent_id IS NULL
             AND todo_id IS NOT NULL)
        )
    """)


def downgrade() -> None:
    # ── 2026-05-18 (Phase F: F5) ──
    # Pre-fix this downgrade ran `ALTER COLUMN parent_kind SET NOT NULL`
    # on a column populated with NULLs by every spec-flow milestone
    # created since 026. On any live DB with spec-flow data the
    # downgrade hard-fails (and the original `caller's responsibility
    # — we don't auto-clean here` note left no machine-enforced
    # safeguard). Refuse the downgrade explicitly so an operator
    # sees the message and decides whether to clean+retry or skip.
    raise NotImplementedError(
        "Migration 027 cannot be auto-downgraded: SET NOT NULL on "
        "milestones.parent_kind would fail against spec-flow rows "
        "(parent_kind=NULL). Operator: either DELETE FROM milestones "
        "WHERE todo_id IS NOT NULL first, or keep this migration "
        "applied. This migration is intentionally one-way."
    )
