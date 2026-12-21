"""v2/schema_migration_guard.py — catch schema-by-side-effect (DDL without a migration).

Founder review of the Odoo/B2B spec (2026-08-11): the API-key table
`dbo.MAS_B2B_OdooApiKey` was created "on first use" via raw SQL inside a service
file — no migration. Schema-by-side-effect: no version control of the schema, no
review of the change, table materialises at runtime. Squad should FLAG when it
introduces a schema change outside a migration file.

Pure review lens over the delivered diff. Flags added DDL (CREATE/ALTER/DROP
TABLE, ADD COLUMN, CREATE INDEX) in a file that is NOT a migration. Never raises.
Surfaced in the finalize summary + emitted as a failure_cause so it's measured.
"""
from __future__ import annotations

import re

# Schema-changing DDL (the risky, migration-worthy kind).
_DDL = re.compile(
    r"\b(CREATE\s+TABLE|ALTER\s+TABLE|DROP\s+TABLE|ADD\s+COLUMN|"
    r"DROP\s+COLUMN|CREATE\s+(?:UNIQUE\s+)?INDEX)\b", re.I)

# A file that legitimately OWNS schema — DDL here is correct, not a smell.
_MIGRATION_MARKERS = (
    "migration", "/migrations/", "alembic/versions/", "migrate/",
    "__migrations__", ".sql",  # a checked-in .sql migration/seed
)


def _is_migration_path(path: str) -> bool:
    p = (path or "").lower()
    return any(m in p for m in _MIGRATION_MARKERS)


def scan(diff_per_file: dict) -> list[dict]:
    """Return files whose ADDED lines introduce schema DDL outside a migration.
    Pure; never raises."""
    out: list[dict] = []
    if not isinstance(diff_per_file, dict):
        return out
    for path, diff in diff_per_file.items():
        if not isinstance(diff, str) or not diff or _is_migration_path(path):
            continue
        added = "\n".join(
            ln[1:] for ln in diff.splitlines()
            if ln.startswith("+") and not ln.startswith("+++"))
        m = _DDL.search(added)
        if m:
            out.append({"file": path, "ddl": m.group(1).upper()})
    return out


def summary_block(findings: list) -> str:
    """Customer/ops-facing honesty note. "" when clean."""
    if not findings:
        return ""
    lines = ["⚠️ Schema change without a migration — add one so it's versioned + reviewable:"]
    for f in findings[:5]:
        lines.append(f"• {f['file']}: `{f['ddl']}` runs from app code, not a migration.")
    return "\n".join(lines)


__all__ = ["scan", "summary_block"]
