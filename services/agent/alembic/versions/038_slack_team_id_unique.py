"""038_slack_team_id_unique — enforce one Slack workspace per tenant

Founder report 2026-05-11: connecting a Slack workspace to a new tenant
silently routes events to whichever older tenant ALSO has that
slack_team_id. Root cause: `_get_tenant_by_team(team_id)` at
slack_events.py:55 does `SELECT * FROM tenants WHERE slack_team_id = %s`
LIMIT 1 — non-deterministic when duplicates exist.

Adds a partial UNIQUE INDEX on slack_team_id (excluding NULLs so
unconnected tenants can coexist freely). Combined with the OAuth-
callback transfer/refuse logic in slack_oauth.py, this guarantees
exactly one tenant per workspace at the DB layer.

Pre-flight check: in production today only `tenant_b83fc28346c2f74d`
holds T07FAH8GF7Y and `tenant_dev_local` holds T07FAH8GF7Y_DEV — no
duplicates, so the index creation succeeds without conflict.

If a future deploy hits a duplicate (operator-introduced), the
migration FAILS LOUD on `CREATE UNIQUE INDEX` — that's the right
behavior. Resolve by manually disconnecting the duplicate tenant
before redeploy.
"""
from alembic import op


revision = "038"
down_revision = "037"
branch_labels = None
depends_on = None


def upgrade():
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_tenants_slack_team_id "
        "ON tenants (slack_team_id) WHERE slack_team_id IS NOT NULL"
    )


def downgrade():
    op.execute("DROP INDEX IF EXISTS uq_tenants_slack_team_id")
