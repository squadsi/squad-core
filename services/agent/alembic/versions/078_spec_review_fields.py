"""078_spec_review_fields — founder spec-review loop fields.

Every spec (any tenant) carries ischecked / rate / didimprove, all nullable and
NULL by default (2026-08-11 standing directive). Mirrors the idempotent ALTERs in
db.py::_run_init_schema_locked (which is what actually adds them in prod); this
migration keeps the CI/test DB and the canonical schema record in sync.

Revision ID: 078
Revises: 077
"""
from alembic import op

revision = "078"
down_revision = "077"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("ALTER TABLE specs ADD COLUMN IF NOT EXISTS ischecked BOOLEAN")
    op.execute("ALTER TABLE specs ADD COLUMN IF NOT EXISTS rate SMALLINT")
    op.execute("ALTER TABLE specs ADD COLUMN IF NOT EXISTS didimprove BOOLEAN")


def downgrade():
    op.execute("ALTER TABLE specs DROP COLUMN IF EXISTS ischecked")
    op.execute("ALTER TABLE specs DROP COLUMN IF EXISTS rate")
    op.execute("ALTER TABLE specs DROP COLUMN IF EXISTS didimprove")
