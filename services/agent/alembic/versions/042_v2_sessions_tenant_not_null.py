"""042_v2_sessions_tenant_not_null — enforce NOT NULL on v2_sessions.tenant_id

Founder ask 2026-05-11 (post-isolation-audit): v2_sessions.tenant_id is
nullable. The live audit found exactly 1 orphan row with tenant_id IS
NULL, but the column being nullable means future code paths could
create more — and a session without a tenant is impossible to scope
correctly downstream (its bot_token lookup, project list, atlas access
all need tenant_id).

This migration:
  1. Cancels any orphan sessions (state = 'cancelled') so they don't
     get picked up by active-session lookups.
  2. Backfills tenant_id from the user record where possible. If the
     user_id is unknown / phone is also missing, the row is hard-
     deleted — there's no meaningful way to recover an unscoped session.
  3. Adds NOT NULL constraint so future code cannot create new orphans.

After this lands, every v2_session is guaranteed to have a tenant_id.
The receive handlers (slack, wa, telegram) already pass tenant_id at
creation; this catches the rare edge case where they didn't.
"""
from alembic import op


revision = "042"
down_revision = "041"
branch_labels = None
depends_on = None


def upgrade():
    # Step 1: backfill from users via phone. Most orphans are sessions
    # created before tenant_id was threaded through the receive handlers.
    op.execute("""
        UPDATE v2_sessions s
        SET tenant_id = u.tenant_id
        FROM users u
        WHERE (s.tenant_id IS NULL OR s.tenant_id = '')
          AND u.phone = s.phone
          AND u.tenant_id IS NOT NULL
    """)

    # Step 2: anything still NULL is unrecoverable — cancel + delete.
    # Keep a count for the operator log.
    op.execute("""
        UPDATE v2_sessions
        SET state = 'cancelled'
        WHERE tenant_id IS NULL OR tenant_id = ''
    """)
    op.execute("""
        DELETE FROM v2_sessions
        WHERE tenant_id IS NULL OR tenant_id = ''
    """)

    # Step 3: enforce NOT NULL.
    op.execute("ALTER TABLE v2_sessions ALTER COLUMN tenant_id SET NOT NULL")


def downgrade():
    op.execute("ALTER TABLE v2_sessions ALTER COLUMN tenant_id DROP NOT NULL")
