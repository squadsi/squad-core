"""060_lessons — learning-memory "lesson" layer (negative-signal memory)

Backs v2/lessons.py — the 3rd memory layer (alongside Atlas = structure,
workspace_memory = what worked). It learns what was WRONG and why from human
corrections, then feeds it back as constraints so the next run doesn't repeat
the mistake.

  * lesson_events — raw captured signals (M0): /feature correct, approval ❌,
    acceptance fail, PR revert, re-explanation.
  * lessons      — distilled, deduped (by trigger_key), promoted-on-support
    lessons (M1/M2) that get retrieved + applied at discovery/spec.

Tenant isolation: FORCE ROW LEVEL SECURITY with a policy mirroring
project_atlas (migration 036). App reads/writes go through a tenant-scoped
cursor that runs `set_config('squadcode.tenant_id', …, true)` first; the
maintenance worker iterates tenants and scopes per-tenant. Anything that
forgets to set the GUC sees ZERO rows — fail closed.

Additive + idempotent (CREATE TABLE IF NOT EXISTS); harmless when the
SQ_LESSONS_ENABLED flag is off (nothing writes/reads until a tenant opts in).
"""
from alembic import op

revision = "060"
down_revision = "059"
branch_labels = None
depends_on = None

_TABLES = ("lessons", "lesson_events")


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS lesson_events (
            id          BIGSERIAL PRIMARY KEY,
            tenant_id   TEXT NOT NULL CHECK (tenant_id <> ''),
            project_id  TEXT NOT NULL DEFAULT '',
            kind        TEXT NOT NULL,
            polarity    TEXT,
            situation   TEXT,
            correction  TEXT,
            trigger_key TEXT,
            spec_id     TEXT,
            created_at  TIMESTAMPTZ DEFAULT now()
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_levents_scope "
        "ON lesson_events (tenant_id, project_id)"
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS lessons (
            id            BIGSERIAL PRIMARY KEY,
            tenant_id     TEXT NOT NULL CHECK (tenant_id <> ''),
            project_id    TEXT NOT NULL DEFAULT '',
            scope         TEXT DEFAULT 'project',
            kind          TEXT,
            polarity      TEXT,
            trigger_key   TEXT NOT NULL,
            antipattern   TEXT,
            correction    TEXT,
            rationale     TEXT,
            evidence      JSONB DEFAULT '[]'::jsonb,
            confidence    DOUBLE PRECISION DEFAULT 0.3,
            support_count INTEGER DEFAULT 1,
            status        TEXT DEFAULT 'candidate',
            stale         BOOLEAN DEFAULT false,
            last_seen     BIGINT DEFAULT 0,
            created_at    TIMESTAMPTZ DEFAULT now(),
            UNIQUE (tenant_id, project_id, trigger_key)
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_lessons_scope "
        "ON lessons (tenant_id, project_id, status)"
    )

    # ── tenant isolation (mirror project_atlas / migration 036) ──────
    for tbl, pol in (("lesson_events", "lesson_events_tenant_iso"),
                     ("lessons", "lessons_tenant_iso")):
        op.execute(f"ALTER TABLE {tbl} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {tbl} FORCE ROW LEVEL SECURITY")
        op.execute(f"DROP POLICY IF EXISTS {pol} ON {tbl}")
        op.execute(
            f"""
            CREATE POLICY {pol} ON {tbl}
                USING (tenant_id = current_setting('squadcode.tenant_id', true))
                WITH CHECK (tenant_id = current_setting('squadcode.tenant_id', true))
            """
        )


def downgrade() -> None:
    for tbl, pol in (("lessons", "lessons_tenant_iso"),
                     ("lesson_events", "lesson_events_tenant_iso")):
        op.execute(f"DROP POLICY IF EXISTS {pol} ON {tbl}")
        op.execute(f"ALTER TABLE {tbl} DISABLE ROW LEVEL SECURITY")
    for tbl in _TABLES:
        op.execute(f"DROP TABLE IF EXISTS {tbl}")
