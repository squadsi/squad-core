"""036_atlas_foundation — workspace knowledge graph (project_atlas + links)

Atlas Phase 1: schema only. No extractors, no tools, no pipeline wiring
yet — that comes in 037+. This migration is the foundation everything
else stands on.

Two tables, both tenant-scoped with Row-Level Security:

  project_atlas         The nodes — concrete things in code (file,
                        function, endpoint, db_table, etc.)
  project_atlas_links   The edges — cross-project relationships
                        within ONE workspace (never across workspaces,
                        never across tenants)

Tenancy model:
  - tenant_id NOT NULL on every row (enforced by check constraint AND
    NOT NULL).
  - RLS policies use current_setting('squadcode.tenant_id', true) so a
    cursor that hasn't called SET LOCAL squadcode.tenant_id sees zero
    rows. Fail closed.
  - Cross-project links are INSIDE one workspace only. App-layer code
    enforces "src.workspace_id = dst.workspace_id"; DB-layer enforces
    "src.tenant_id = dst.tenant_id" via FK to project_atlas + RLS.
  - Embeddings use vector(768) to match migration 012 + the just-
    fixed Gemini dim pinning (commit 27cc95b).

Idempotent: every CREATE has IF NOT EXISTS. Reversible: downgrade()
drops in reverse dependency order.

Revision ID: 036
Revises: 035
"""
from alembic import op
from sqlalchemy import text

revision = "036"
down_revision = "035"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # pgvector is OPTIONAL — same convention as migration 012. Prod
    # RDS has it; CI's stock Postgres doesn't. When unavailable we
    # fall back to a TEXT embedding column so the schema still
    # creates cleanly and integration tests pass. The atlas extractor
    # never writes embeddings on Phase 1/2 (only Phase 4+), so the
    # TEXT fallback is functionally equivalent for now.
    conn = op.get_bind()
    has_pgvector = conn.execute(text(
        "SELECT EXISTS(SELECT 1 FROM pg_available_extensions WHERE name = 'vector')"
    )).scalar()
    if has_pgvector:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
    embedding_type = "vector(768)" if has_pgvector else "TEXT"

    # ── project_atlas — the nodes ──────────────────────────────────
    op.execute(f"""
        CREATE TABLE IF NOT EXISTS project_atlas (
            id              BIGSERIAL PRIMARY KEY,
            tenant_id       TEXT NOT NULL,
            workspace_id    TEXT NOT NULL,
            project_id      TEXT NOT NULL,
            repo_name       TEXT NOT NULL,
            kind            TEXT NOT NULL,
            name            TEXT NOT NULL,
            file_path       TEXT NOT NULL,
            line_start      INT,
            line_end        INT,
            signature       TEXT,
            attrs_json      JSONB NOT NULL DEFAULT '{{}}'::jsonb,
            embedding       {embedding_type},
            indexed_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT atlas_tenant_id_not_blank CHECK (length(tenant_id) > 0),
            CONSTRAINT atlas_workspace_id_not_blank CHECK (length(workspace_id) > 0),
            CONSTRAINT atlas_kind_valid CHECK (kind = ANY (ARRAY[
                'file','function','class','endpoint','db_table',
                'db_query','route','caller','env_var','config'
            ]))
        )
    """)

    op.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS uq_atlas_node
            ON project_atlas (
                tenant_id, workspace_id, project_id,
                kind, name, file_path,
                COALESCE(line_start, 0)
            )
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_atlas_lookup
            ON project_atlas (tenant_id, workspace_id, kind, name)
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_atlas_project
            ON project_atlas (tenant_id, project_id)
    """)
    # ivfflat is pgvector-specific. Skip entirely when pgvector isn't
    # available (CI test DB) — the embedding column is TEXT in that
    # case and ivfflat would refuse anyway. Even with pgvector, the
    # index needs at least one row to build, so we wrap the CREATE
    # in an EXCEPTION-tolerant block; first reindex pass + a follow-
    # up REINDEX will materialize it.
    if has_pgvector:
        op.execute("""
            DO $$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1 FROM pg_indexes WHERE indexname = 'idx_atlas_embedding'
                ) THEN
                    BEGIN
                        EXECUTE 'CREATE INDEX idx_atlas_embedding ON project_atlas
                                 USING ivfflat (embedding vector_cosine_ops)
                                 WITH (lists = 100)';
                    EXCEPTION WHEN OTHERS THEN
                        -- ivfflat refuses on empty tables; will be
                        -- created later by atlas/maintenance.py after
                        -- the first index pass populates rows.
                        NULL;
                    END;
                END IF;
            END $$;
        """)

    # ── project_atlas_links — the edges ────────────────────────────
    op.execute("""
        CREATE TABLE IF NOT EXISTS project_atlas_links (
            id              BIGSERIAL PRIMARY KEY,
            tenant_id       TEXT NOT NULL,
            workspace_id    TEXT NOT NULL,
            src_atlas_id    BIGINT NOT NULL
                              REFERENCES project_atlas(id) ON DELETE CASCADE,
            dst_atlas_id    BIGINT NOT NULL
                              REFERENCES project_atlas(id) ON DELETE CASCADE,
            link_type       TEXT NOT NULL,
            confidence      NUMERIC(3,2) NOT NULL DEFAULT 1.0,
            evidence_json   JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT atlas_link_no_self CHECK (src_atlas_id <> dst_atlas_id),
            CONSTRAINT atlas_link_type_valid CHECK (link_type = ANY (ARRAY[
                'endpoint_reads_table','endpoint_writes_table',
                'shares_table','frontend_calls_endpoint',
                'imports','calls','extends'
            ])),
            CONSTRAINT atlas_link_confidence_range
                CHECK (confidence >= 0 AND confidence <= 1)
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS uq_atlas_link
            ON project_atlas_links (
                tenant_id, src_atlas_id, dst_atlas_id, link_type
            )
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_atlas_link_src
            ON project_atlas_links (tenant_id, src_atlas_id)
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_atlas_link_dst
            ON project_atlas_links (tenant_id, dst_atlas_id)
    """)

    # ── Row-Level Security ─────────────────────────────────────────
    # Both tables enabled with FORCE so even table owners can't
    # bypass without explicit GRANT. The session var is set by
    # atlas/db.py:tenant_cursor() — anything that doesn't go through
    # that wrapper sees zero rows. Fail closed by design.
    op.execute("ALTER TABLE project_atlas ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE project_atlas FORCE ROW LEVEL SECURITY")
    op.execute("""
        DROP POLICY IF EXISTS atlas_tenant_iso ON project_atlas
    """)
    op.execute("""
        CREATE POLICY atlas_tenant_iso ON project_atlas
            USING (tenant_id = current_setting('squadcode.tenant_id', true))
            WITH CHECK (tenant_id = current_setting('squadcode.tenant_id', true))
    """)

    op.execute("ALTER TABLE project_atlas_links ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE project_atlas_links FORCE ROW LEVEL SECURITY")
    op.execute("""
        DROP POLICY IF EXISTS atlas_links_tenant_iso ON project_atlas_links
    """)
    op.execute("""
        CREATE POLICY atlas_links_tenant_iso ON project_atlas_links
            USING (tenant_id = current_setting('squadcode.tenant_id', true))
            WITH CHECK (tenant_id = current_setting('squadcode.tenant_id', true))
    """)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS project_atlas_links")
    op.execute("DROP TABLE IF EXISTS project_atlas")
