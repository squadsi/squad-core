"""test_projects_migration_091 — Phase 2a schema is additive, idempotent,
lock-safe; the status CHECK only grows."""
from __future__ import annotations

import importlib.util
import pathlib
import sys
import types

_PATH = (pathlib.Path(__file__).resolve().parents[1] / "alembic" / "versions"
         / "091_projects_inventory.py")


def _load(fake_op=None):
    stub = types.ModuleType("alembic")
    stub.op = fake_op or types.SimpleNamespace()
    saved = sys.modules.get("alembic")
    sys.modules["alembic"] = stub
    try:
        spec = importlib.util.spec_from_file_location("mig091", _PATH)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        if saved is not None:
            sys.modules["alembic"] = saved
        else:
            sys.modules.pop("alembic", None)


M = _load()


def test_chain():
    assert M.revision == "091" and M.down_revision == "090"


def test_status_check_is_a_superset():
    assert set(M.OLD_STATUSES) < set(M.STATUSES) and "inventory_review" in M.STATUSES
    assert set(M.OLD_STATUSES) == {"draft", "kickoff", "inventory", "correction", "planning",
                                   "executing", "paused", "done", "archived"}  # = 089


def test_additive_and_idempotent():
    for _n, ddl in M.NEW_TABLES:
        assert "CREATE TABLE IF NOT EXISTS" in ddl
    for ddl in M.NEW_TABLE_INDEXES:
        assert "IF NOT EXISTS" in ddl
    for _t, ddl in M.ALTERS:
        assert _t == "initiative_code_links"
        assert all("ADD COLUMN IF NOT EXISTS" in p for p in ddl.split(","))
        assert "NOT NULL" not in ddl.upper() and "DEFAULT" not in ddl.upper()


class _Res:
    def __init__(self, row=None):
        self.row = row

    def fetchone(self):
        return self.row


class _Bind:
    def __init__(self, existing=()):
        self.sql, self.existing = [], set(existing)

    def exec_driver_sql(self, sql):
        self.sql.append(sql)
        if "pg_constraint" in sql:
            return _Res((1,) if any(n in sql for n in self.existing) else None)
        return _Res()


class _Ctx:
    def autocommit_block(self):
        import contextlib
        return contextlib.nullcontext()


def _run(existing=()):
    bind = _Bind(existing)
    mod = _load(types.SimpleNamespace(get_bind=lambda: bind, get_context=lambda: _Ctx()))
    mod.upgrade()
    return bind.sql


def test_upgrade_lock_timeout_and_rerunnable():
    sql = _run()
    assert sql[0] == "SET lock_timeout = '3s'" and sql[-1] == "RESET lock_timeout"
    assert any("ADD CONSTRAINT initiative_code_links_health_check" in s for s in sql)
    assert any("initiatives_status_check" in s and "inventory_review" in s for s in sql)
    again = _run(existing=("initiative_code_links_health_check",))
    assert not any("ADD CONSTRAINT initiative_code_links_health_check" in s for s in again)
    assert not any(s.upper().startswith(("DROP TABLE", "TRUNCATE", "DELETE")) for s in sql)
