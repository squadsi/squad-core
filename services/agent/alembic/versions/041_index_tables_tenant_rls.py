"""041_index_tables_tenant_id — backfill tenant_id on indexer tables

Founder ask 2026-05-11 (post-isolation-audit): three tables that back
the agent's search/file tools had NO tenant_id column at all —
`code_index` (FTS), `index_meta` (per-repo metadata), and `index_events`
(the live-tail diagnostic log). Filter was project_id-only at the app
layer; a buggy or malicious caller passing a foreign project_id could
read another tenant's source code.

PHASE A (this migration): add tenant_id column, backfill from
projects.tenant_id, enforce NOT NULL, add (tenant_id, project_id)
index. The app code is updated in the same commit to WRITE tenant_id
on every insert + ALWAYS filter reads by it.

PHASE B (next migration, after all read sites are confirmed to filter
by tenant_id): enable FORCE ROW LEVEL SECURITY with a policy mirroring
project_atlas. Splitting it this way avoids a hard cutover that would
break every callsite reading these tables without a SET LOCAL
squadcode.tenant_id — there are ~20 such sites.

After Phase A: a forgotten tenant filter still leaks, BUT
  - the column exists so any future code review / lint can flag it
  - new writes carry the tenant identity → Phase B can flip the RLS
    switch instantly when ready, no further data fix needed.
"""
from alembic import op


revision = "041"
down_revision = "040"
branch_labels = None
depends_on = None


def upgrade():
    for tbl in ("code_index", "index_meta", "index_events"):
        op.execute(f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS tenant_id TEXT")
        op.execute(f"""
            UPDATE {tbl} t
            SET tenant_id = p.tenant_id
            FROM projects p
            WHERE p.id = t.project_id
              AND (t.tenant_id IS NULL OR t.tenant_id = '')
        """)
        # Orphans (project deleted, or never had tenant_id) are data
        # corruption; drop them so NOT NULL succeeds. Code/metadata for
        # a deleted project is unreachable anyway.
        op.execute(f"DELETE FROM {tbl} WHERE tenant_id IS NULL OR tenant_id = ''")
        op.execute(f"ALTER TABLE {tbl} ALTER COLUMN tenant_id SET NOT NULL")

    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_code_index_tenant "
        "ON code_index (tenant_id, project_id, repo_name)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_index_meta_tenant "
        "ON index_meta (tenant_id, project_id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_index_events_tenant_ts "
        "ON index_events (tenant_id, ts DESC)"
    )


def downgrade():
    # ── 2026-05-18 (Phase F: F7) ──
    # Pre-fix this only DROPped NOT NULL — it didn't drop the
    # column, indexes, or any RLS-prep that the upgrade added.
    # Downgrade-then-upgrade cycles left a noisy schema (duplicate
    # indexes, lingering tenant_id column). Now symmetric: drop the
    # three indexes the upgrade added before dropping the constraint.
    # We do NOT drop the `tenant_id` column itself because earlier
    # migrations may have already added it; leaving it intact is the
    # least surprising back-out.
    op.execute("DROP INDEX IF EXISTS idx_code_index_tenant")
    op.execute("DROP INDEX IF EXISTS idx_index_meta_tenant")
    op.execute("DROP INDEX IF EXISTS idx_index_events_tenant_ts")
    for tbl in ("code_index", "index_meta", "index_events"):
        op.execute(f"ALTER TABLE {tbl} ALTER COLUMN tenant_id DROP NOT NULL")
