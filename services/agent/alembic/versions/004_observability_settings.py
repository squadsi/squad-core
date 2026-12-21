"""004_observability_settings

Adds per-workspace/project observability action settings.
Controls what SquadCode does when Sentry/Grafana fires:
  auto_fix | ask | ignore

Revision ID: 004
Revises: 003
"""
from alembic import op
import sqlalchemy as sa

revision = '004'
down_revision = '003'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'observability_settings',
        sa.Column('id',           sa.Integer(),  primary_key=True),
        sa.Column('workspace_id', sa.Text(),     nullable=False),
        sa.Column('project_id',   sa.Text(),     nullable=False, server_default=''),
        sa.Column('source',       sa.Text(),     nullable=False),   # sentry | grafana
        sa.Column('min_severity', sa.Text(),     nullable=False, server_default='error'),  # fatal | error | warning
        sa.Column('action',       sa.Text(),     nullable=False, server_default='ask'),    # auto_fix | ask | ignore
        sa.Column('created_at',   sa.TIMESTAMP(timezone=True), server_default=sa.text('NOW()')),
        sa.Column('updated_at',   sa.TIMESTAMP(timezone=True), server_default=sa.text('NOW()')),
        sa.UniqueConstraint('workspace_id', 'project_id', 'source', name='uq_obs_settings'),
    )
    op.create_index('ix_obs_settings_workspace', 'observability_settings', ['workspace_id'])


def downgrade():
    op.drop_index('ix_obs_settings_workspace', table_name='observability_settings')
    op.drop_table('observability_settings')
