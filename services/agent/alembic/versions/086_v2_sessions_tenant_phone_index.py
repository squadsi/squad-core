"""086_v2_sessions_tenant_phone_index — tenant-scoped v2 session lookups (W1)

Audit v2-core S3: v2 session lookup/creation was keyed on phone only, so a
phone registered under two tenants could resolve the OTHER tenant's session.
db.get_active_v2_session and db.create_v2_session now always filter on
`tenant_id` (fail closed without one). This composite index serves those
probes (`tenant_id = %s AND phone = %s AND state ...`); the existing
phone-only indexes stay for the remaining phone-keyed scans.

Non-unique on purpose: existing prod data may already hold duplicate active
sessions per (tenant, phone) (audit B6), and a UNIQUE build would fail the
migration. The single source of truth for this DDL is
security/v2_tenant_scope.py (db.init_schema runs the same statement at boot).

Revision ID: 086
Revises: 085
"""
from alembic import op

revision = "086"
down_revision = "085"
branch_labels = None
depends_on = None

# Inlined (not imported from security.v2_tenant_scope) so this migration stays
# frozen even if the app module changes later. Must equal
# security.v2_tenant_scope.V2_SESSION_TENANT_INDEX_DDL — a unit test pins that.
_UPGRADE = (
    "CREATE INDEX IF NOT EXISTS idx_v2_sessions_tenant_phone_state "
    "ON v2_sessions(tenant_id, phone, state)",
)


def upgrade() -> None:
    for stmt in _UPGRADE:
        op.execute(stmt)


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_v2_sessions_tenant_phone_state")
