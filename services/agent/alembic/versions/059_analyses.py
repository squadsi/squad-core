"""059_analyses — persisted, reusable codebase analyses (2026-06-14)

Backs the `/analyze` command. Today the read-only discovery pass
(`DiscoveryAgent`) runs on every spec, produces a rich report, and is
DISCARDED after grounding spec-gen. `/analyze` runs that same pass on
demand and PERSISTS it here so:

  * the customer gets the report back with a ref code (`AN-XXXXXX`), and
  * a later `/build AN-XXXXXX` rehydrates the stored discovery as
    pre-computed grounding and runs the normal spec pipeline WITHOUT
    re-investigating.

`discovery_report` (JSONB) is the full `dataclasses.asdict(DiscoveryReport)`
so the report can be rehydrated into the `discovery_*` session keys that
`generate_spec` reads. The flat columns (`discovery_summary`,
`discovery_affected_project_ids`, `discovery_confidence`) are denormalized
for cheap listing/display.

Additive + idempotent (CREATE TABLE IF NOT EXISTS); harmless when the
analyze-cmd-enabled flag is off.
"""
from alembic import op

revision = "059"
down_revision = "058"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS analyses (
            id                              TEXT PRIMARY KEY,
            tenant_id                       TEXT NOT NULL DEFAULT '',
            session_id                      TEXT NOT NULL DEFAULT '',
            ref_code                        TEXT NOT NULL UNIQUE,
            phone                           TEXT NOT NULL DEFAULT '',
            channel                         TEXT NOT NULL DEFAULT 'whatsapp',
            workspace_id                    TEXT NOT NULL DEFAULT '',
            user_message                    TEXT NOT NULL DEFAULT '',
            discovery_report                JSONB NOT NULL DEFAULT '{}'::jsonb,
            discovery_summary               TEXT NOT NULL DEFAULT '',
            discovery_affected_project_ids  JSONB NOT NULL DEFAULT '[]'::jsonb,
            discovery_confidence            REAL NOT NULL DEFAULT 0.0,
            state                           TEXT NOT NULL DEFAULT 'completed',
            created_at                      TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at                      TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_analyses_tenant ON analyses(tenant_id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_analyses_phone ON analyses(phone)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_analyses_created "
        "ON analyses(created_at DESC)"
    )
    # ref_code already has a UNIQUE constraint (implicit index); no extra
    # index needed for lookup-by-ref.


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_analyses_created")
    op.execute("DROP INDEX IF EXISTS idx_analyses_phone")
    op.execute("DROP INDEX IF EXISTS idx_analyses_tenant")
    op.execute("DROP TABLE IF EXISTS analyses")
