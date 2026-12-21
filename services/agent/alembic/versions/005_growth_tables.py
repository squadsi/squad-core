"""005_growth_tables

Adds referrals and waitlist tables for Phase 7 (Distribution & Growth).

Revision ID: 005
Revises: 004
"""
from alembic import op
import sqlalchemy as sa

revision = '005'
down_revision = '004'
branch_labels = None
depends_on = None


def upgrade():
    # Referral codes — tenants share these to earn rewards
    op.create_table(
        'referrals',
        sa.Column('id',          sa.Integer(),  primary_key=True),
        sa.Column('code',        sa.Text(),     nullable=False, unique=True),
        sa.Column('tenant_id',   sa.Text(),     nullable=False),
        sa.Column('clicks',      sa.Integer(),  nullable=False, server_default='0'),
        sa.Column('conversions', sa.Integer(),  nullable=False, server_default='0'),
        sa.Column('created_at',  sa.TIMESTAMP(timezone=True), server_default=sa.text('NOW()')),
    )
    op.create_index('ix_referrals_code',      'referrals', ['code'])
    op.create_index('ix_referrals_tenant_id', 'referrals', ['tenant_id'])

    # Track which tenant was referred by which code (on conversion)
    op.create_table(
        'referral_conversions',
        sa.Column('id',              sa.Integer(), primary_key=True),
        sa.Column('referral_code',   sa.Text(),    nullable=False),
        sa.Column('referred_email',  sa.Text(),    nullable=False),
        sa.Column('referred_tenant', sa.Text(),    nullable=True),
        sa.Column('converted_at',    sa.TIMESTAMP(timezone=True), server_default=sa.text('NOW()')),
    )
    op.create_index('ix_ref_conv_code', 'referral_conversions', ['referral_code'])

    # Enterprise waitlist
    op.create_table(
        'waitlist',
        sa.Column('id',          sa.Integer(), primary_key=True),
        sa.Column('email',       sa.Text(),    nullable=False, unique=True),
        sa.Column('company',     sa.Text(),    nullable=True),
        sa.Column('team_size',   sa.Text(),    nullable=True),
        sa.Column('use_case',    sa.Text(),    nullable=True),
        sa.Column('ref_code',    sa.Text(),    nullable=True),
        sa.Column('created_at',  sa.TIMESTAMP(timezone=True), server_default=sa.text('NOW()')),
    )
    op.create_index('ix_waitlist_email', 'waitlist', ['email'])


def downgrade():
    op.drop_index('ix_waitlist_email',   table_name='waitlist')
    op.drop_table('waitlist')
    op.drop_index('ix_ref_conv_code',    table_name='referral_conversions')
    op.drop_table('referral_conversions')
    op.drop_index('ix_referrals_tenant_id', table_name='referrals')
    op.drop_index('ix_referrals_code',   table_name='referrals')
    op.drop_table('referrals')
