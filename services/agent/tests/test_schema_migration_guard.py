"""test_schema_migration_guard.py — DDL-without-a-migration review lens."""
from __future__ import annotations

from v2.schema_migration_guard import scan, summary_block

# The Odoo case: CREATE TABLE added inside a service file (not a migration).
_ODOO = {
    "dashboard/services/odoo_api_key_services.py": (
        "@@\n"
        "+    def _ensure_table(self):\n"
        "+        cursor.execute(\"CREATE TABLE dbo.MAS_B2B_OdooApiKey (id INT ...)\")\n"
    )
}


def test_flags_ddl_in_service_file():
    f = scan(_ODOO)
    assert len(f) == 1 and f[0]["ddl"] == "CREATE TABLE"
    assert "odoo_api_key_services" in f[0]["file"]


def test_clean_when_ddl_is_in_a_migration():
    diff = {"alembic/versions/078_x.py": "@@\n+    op.execute(\"ALTER TABLE specs ADD COLUMN x\")\n"}
    assert scan(diff) == []
    diff2 = {"db/migrations/0003_add.sql": "@@\n+CREATE TABLE t (id int);\n"}
    assert scan(diff2) == []


def test_only_added_lines_count():
    diff = {"x.py": "@@\n-  cursor.execute('CREATE TABLE old')\n+  return ok\n"}
    assert scan(diff) == []  # the CREATE TABLE was REMOVED


def test_no_flag_without_ddl():
    assert scan({"x.py": "@@\n+  x = 1\n+  return x\n"}) == []


def test_never_raises():
    assert scan(None) == [] and scan({"a": None, "b": 3}) == []


def test_summary_renders_and_empty():
    assert "without a migration" in summary_block(scan(_ODOO))
    assert summary_block([]) == ""
