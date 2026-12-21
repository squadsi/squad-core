"""015_slack_socket_mode

Add slack_app_token to tenants for Socket Mode connections.
Each tenant needs an App-Level Token (xapp-...) for its own WebSocket.

Revision ID: 015
Revises: 014
"""
from alembic import op
from sqlalchemy import text

revision = '015'
down_revision = '014'
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()

    # App-Level Token for Socket Mode (xapp-...)
    conn.execute(text(
        "ALTER TABLE tenants ADD COLUMN IF NOT EXISTS slack_app_token TEXT"
    ))

    # Track Socket Mode enablement per tenant
    conn.execute(text(
        "ALTER TABLE tenants ADD COLUMN IF NOT EXISTS slack_socket_mode BOOLEAN DEFAULT FALSE"
    ))


def downgrade() -> None:
    op.execute("ALTER TABLE tenants DROP COLUMN IF EXISTS slack_app_token")
    op.execute("ALTER TABLE tenants DROP COLUMN IF EXISTS slack_socket_mode")
