"""006_memory_flywheel

Adds tenant_patterns and memory_ab_tests tables for Phase 8 (Memory Flywheel).

Revision ID: 006
Revises: 005
"""
from alembic import op
import sqlalchemy as sa

revision = '006'
down_revision = '005'
branch_labels = None
depends_on = None


def upgrade():
    # Extracted recurring patterns per tenant/project
    op.create_table(
        'tenant_patterns',
        sa.Column('id',           sa.Integer(),  primary_key=True),
        sa.Column('tenant_id',    sa.Text(),     nullable=False),
        sa.Column('project_id',   sa.Text(),     nullable=True),
        sa.Column('workspace_id', sa.Text(),     nullable=True),
        sa.Column('task_type',    sa.Text(),     nullable=False),   # e.g. "bug_fix", "feature", "refactor"
        sa.Column('pattern',      sa.Text(),     nullable=False),   # the learned insight
        sa.Column('occurrences',  sa.Integer(),  nullable=False, server_default='1'),
        sa.Column('confidence',   sa.Float(),    nullable=False, server_default='0.3'),
        sa.Column('source',       sa.Text(),     nullable=True),    # "extractor" | "manual"
        sa.Column('created_at',   sa.TIMESTAMP(timezone=True), server_default=sa.text('NOW()')),
        sa.Column('updated_at',   sa.TIMESTAMP(timezone=True), server_default=sa.text('NOW()')),
    )
    op.create_index('ix_tenant_patterns_tenant',    'tenant_patterns', ['tenant_id'])
    op.create_index('ix_tenant_patterns_project',   'tenant_patterns', ['project_id'])
    op.create_index('ix_tenant_patterns_workspace', 'tenant_patterns', ['workspace_id'])

    # A/B test: tasks with vs without memory context
    op.create_table(
        'memory_ab_tests',
        sa.Column('id',              sa.Integer(), primary_key=True),
        sa.Column('session_id',      sa.Text(),    nullable=False, unique=True),
        sa.Column('tenant_id',       sa.Text(),    nullable=True),
        sa.Column('workspace_id',    sa.Text(),    nullable=True),
        sa.Column('memory_enabled',  sa.Boolean(), nullable=False, server_default='true'),
        sa.Column('patterns_count',  sa.Integer(), nullable=False, server_default='0'),
        sa.Column('task_type',       sa.Text(),    nullable=True),
        sa.Column('outcome',         sa.Text(),    nullable=True),  # "success" | "failed" | "pending"
        sa.Column('created_at',      sa.TIMESTAMP(timezone=True), server_default=sa.text('NOW()')),
        sa.Column('completed_at',    sa.TIMESTAMP(timezone=True), nullable=True),
    )
    op.create_index('ix_memory_ab_tenant',    'memory_ab_tests', ['tenant_id'])
    op.create_index('ix_memory_ab_workspace', 'memory_ab_tests', ['workspace_id'])


def downgrade():
    op.drop_index('ix_memory_ab_workspace',      table_name='memory_ab_tests')
    op.drop_index('ix_memory_ab_tenant',         table_name='memory_ab_tests')
    op.drop_table('memory_ab_tests')
    op.drop_index('ix_tenant_patterns_workspace', table_name='tenant_patterns')
    op.drop_index('ix_tenant_patterns_project',   table_name='tenant_patterns')
    op.drop_index('ix_tenant_patterns_tenant',    table_name='tenant_patterns')
    op.drop_table('tenant_patterns')
