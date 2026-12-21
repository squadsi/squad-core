"""056_atlas_body_snippet — Atlas content snippets (Plan A, 2026-05-26)

Adds `body_snippet TEXT` to `project_atlas` so the discovery agent can
read small function/class/db_table bodies inline from Atlas instead of
cloning the repo + calling `read_file` for every node.

**Why:** the spec_0dc2c4cc8691423f run burned 60–80 s of its 180 s
discovery deadline on `git clone` calls that fired the FIRST time
`read_file` touched each project's repo. The model had already gotten
the file path + line range from `atlas_lookup` — for nodes whose body
fits in ~40 lines, the snippet is enough; cloning the entire repo to
read 20 lines of a `LeadService.cs` interface is gross over-fetch.

This migration is the storage half. The extractor pass (csharp.py,
python.py, typescript.py) populates `body_snippet` at index time;
`atlas_lookup` / `atlas_endpoint` / `atlas_table` gain an
`include_body` flag that includes the snippet in returned nodes when
the caller asks for it. Existing rows just return NULL until reindexed.

Nullable + idempotent — re-running 055→056 is safe.

Revision ID: 056
Revises: 055
"""
from alembic import op

revision = "056"
down_revision = "055"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE project_atlas
        ADD COLUMN IF NOT EXISTS body_snippet TEXT
    """)


def downgrade() -> None:
    # Nullable column, no FK — drop is safe. Indexed_at + downstream
    # rollups don't read body_snippet, so the only loss is the cached
    # snippet text itself; the next reindex repopulates.
    op.execute("""
        ALTER TABLE project_atlas
        DROP COLUMN IF EXISTS body_snippet
    """)
