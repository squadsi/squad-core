"""090_raci_templates_seed — the 4 fixed RACI templates (Projects Phase 1, R8.5).

Data-only: inserts owner / lead / contributor / viewer into raci_templates
(created EMPTY by 089) as GLOBAL rows (tenant_id NULL), version 1. Idempotent
(skips a key that already exists); touches no other table, takes no lock
beyond the inserted rows. The cells are FROZEN here and pinned to
initiatives/raci.TEMPLATES by tests/test_projects_raci.py.

cells_json = {"cells": {decision_type: R|A|C|I}, "decision_types":
{decision_type: {"kind": business|technical, "irreversible": bool}}}.

Revision ID: 090
Revises: 089
"""
import json

from alembic import op

revision = "090"
down_revision = "089"
branch_labels = None
depends_on = None

DECISION_TYPES = {
    "charter_approval": {"kind": "business", "irreversible": False},
    "scope_change": {"kind": "business", "irreversible": False},
    "plan_approval": {"kind": "business", "irreversible": False},
    "milestone_checkin": {"kind": "business", "irreversible": False},
    "risk_acceptance": {"kind": "business", "irreversible": False},
    "open_question": {"kind": "business", "irreversible": False},
    "handoff": {"kind": "business", "irreversible": True},
    "technical_approach": {"kind": "technical", "irreversible": False},
    "inventory_correction": {"kind": "technical", "irreversible": False},
    "code_ownership": {"kind": "technical", "irreversible": False},
    "merge_policy": {"kind": "technical", "irreversible": True},
}


def _cells(business, technical):
    return {t: (business if c["kind"] == "business" else technical)
            for t, c in DECISION_TYPES.items()}


TEMPLATES = (
    ("owner", "Owner", _cells("A", "A")),
    ("lead", "Lead", _cells("C", "A")),
    ("contributor", "Contributor", _cells("I", "C")),
    ("viewer", "Viewer", _cells("I", "I")),
)


def _q(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def insert_sql(key: str, name: str, cells: dict) -> str:
    payload = json.dumps({"cells": cells, "decision_types": DECISION_TYPES}, sort_keys=True)
    return (
        "INSERT INTO raci_templates (key, tenant_id, name, cells_json, version) "
        f"SELECT {_q(key)}, NULL, {_q(name)}, CAST({_q(payload)} AS jsonb), 1 "
        "WHERE NOT EXISTS (SELECT 1 FROM raci_templates "
        f"WHERE key = {_q(key)} AND tenant_id IS NULL)"
    )


def upgrade() -> None:
    for key, name, cells in TEMPLATES:
        op.execute(insert_sql(key, name, cells))


def downgrade() -> None:
    op.execute(
        "DELETE FROM raci_templates WHERE tenant_id IS NULL AND key IN "
        "('owner', 'lead', 'contributor', 'viewer')")
