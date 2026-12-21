"""028_coolify_preview_schema — per-project Coolify preview config + pair wiring

Introduces two additive tables used by the Coolify verify/reproduce phases:

1. `project_preview_config` — one row per repo that has preview previews enabled.
   Tells the pipeline which Coolify project_uuid + server_uuid to use, which
   build pack to invoke (nixpacks vs dockerfile vs dockercompose), which ports
   to expose, and which env vars to inject (as a template — values resolved at
   preview-creation time, secrets never stored here).

2. `project_pair_config` — describes how two projects wire together when a
   task spans both. Used by the joint-preview generator to render a
   docker-compose.yml that wires frontend.API_URL → http://backend:PORT.

Both tables are additive and lookup-by-string (no FK to projects) so that
onboarding new repos doesn't require a schema change. Revoking preview for a
repo = `DELETE FROM project_preview_config WHERE repo = ...`.

Revision ID: 028
Revises: 027
"""
from alembic import op

revision = "028"
down_revision = "027"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS project_preview_config (
            id SERIAL PRIMARY KEY,
            repo TEXT NOT NULL UNIQUE,
            coolify_project_uuid TEXT,
            coolify_server_uuid TEXT,
            coolify_project_name TEXT NOT NULL,
            build_pack TEXT NOT NULL DEFAULT 'nixpacks',
            build_context_path TEXT DEFAULT '.',
            ports_exposes TEXT,
            env_template JSONB NOT NULL DEFAULT '{}'::jsonb,
            service_name TEXT,
            internal_port INTEGER,
            healthcheck_path TEXT DEFAULT '/',
            enabled BOOLEAN NOT NULL DEFAULT TRUE,
            notes TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT project_preview_config_build_pack_valid
                CHECK (build_pack IN ('nixpacks', 'dockerfile', 'dockercompose', 'static'))
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_project_preview_config_enabled "
        "ON project_preview_config (enabled) WHERE enabled = TRUE"
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS project_pair_config (
            id SERIAL PRIMARY KEY,
            frontend_repo TEXT NOT NULL,
            backend_repo TEXT NOT NULL,
            frontend_env_key TEXT NOT NULL,
            backend_service_alias TEXT,
            extra_env JSONB NOT NULL DEFAULT '{}'::jsonb,
            notes TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE (frontend_repo, backend_repo)
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_project_pair_config_frontend "
        "ON project_pair_config (frontend_repo)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_project_pair_config_backend "
        "ON project_pair_config (backend_repo)"
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS preview_deployments (
            id SERIAL PRIMARY KEY,
            session_id TEXT,
            milestone_id TEXT,
            repo TEXT NOT NULL,
            branch TEXT NOT NULL,
            phase TEXT NOT NULL,
            coolify_application_uuid TEXT NOT NULL,
            coolify_deployment_uuid TEXT,
            coolify_project_uuid TEXT,
            fqdn TEXT,
            url TEXT,
            status TEXT NOT NULL DEFAULT 'pending',
            error TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            ready_at TIMESTAMPTZ,
            stopped_at TIMESTAMPTZ,
            CONSTRAINT preview_deployments_phase_valid
                CHECK (phase IN ('reproduce', 'verify', 'joint_verify', 'manual'))
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_preview_deployments_session "
        "ON preview_deployments (session_id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_preview_deployments_milestone "
        "ON preview_deployments (milestone_id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_preview_deployments_status "
        "ON preview_deployments (status) WHERE status IN ('pending', 'running')"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS preview_deployments")
    op.execute("DROP TABLE IF EXISTS project_pair_config")
    op.execute("DROP TABLE IF EXISTS project_preview_config")
