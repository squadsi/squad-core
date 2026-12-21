"""test_projects_migration_089 — Phase 0 schema is additive, idempotent and
lock-safe; roadmap milestones live in epic_phases, never the legacy
`milestones` table (R2.5)."""
from __future__ import annotations

import importlib.util
import pathlib
import re
import sys
import types

_PATH = (pathlib.Path(__file__).resolve().parents[1] / "alembic" / "versions"
         / "089_projects_foundations.py")


def _load(fake_op=None):
    alembic_stub = types.ModuleType("alembic")
    alembic_stub.op = fake_op or types.SimpleNamespace()
    saved = sys.modules.get("alembic")
    sys.modules["alembic"] = alembic_stub
    try:
        spec = importlib.util.spec_from_file_location("mig089", _PATH)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        if saved is not None:
            sys.modules["alembic"] = saved
        else:
            sys.modules.pop("alembic", None)


M = _load()


def test_revision_chain():
    assert M.revision == "089" and M.down_revision == "088"
    versions = sorted(p.name[:3] for p in _PATH.parent.glob("[0-9][0-9][0-9]_*.py"))
    assert versions.count("089") == 1 and versions.index("089") == versions.index("088") + 1


def test_required_tables_present_and_idempotent():
    names = [n for n, _ in M.NEW_TABLES]
    assert set(names) >= {"initiatives", "initiative_repos", "initiative_code_links",
                          "decision_log", "raci_templates", "raci_assignments", "jev_calls"}
    for _n, ddl in M.NEW_TABLES:
        assert "CREATE TABLE IF NOT EXISTS" in ddl
    for ddl in M.NEW_TABLE_INDEXES:
        assert "IF NOT EXISTS" in ddl


def test_alters_are_nullable_no_default_metadata_only():
    for _t, ddl in M.ALTERS:
        assert ddl.startswith("ALTER TABLE")
        for part in ddl.split(","):
            assert "ADD COLUMN IF NOT EXISTS" in part
        assert "DEFAULT" not in ddl.upper()
        assert "NOT NULL" not in ddl.upper()
        assert "REFERENCES" not in ddl.upper()  # no FK scan/lock on hot tables
        assert "DROP" not in ddl.upper()


def test_spec_and_epic_columns():
    alters = dict(M.ALTERS)
    for col in ("initiative_id", "feature_id", "milestone_id", "started_at",
                "finished_at", "pr_opened_at", "merged_at"):
        assert f"ADD COLUMN IF NOT EXISTS {col} " in alters["specs"]
    assert "initiative_id" in alters["epics"]
    for col in ("outcome", "checkin_state", "checkin_at"):
        assert col in alters["epic_phases"]
    assert "detail_level" in alters["epic_specs"]


def test_existing_table_indexes_are_concurrent():
    for _name, ddl in M.CONCURRENT_INDEXES:
        assert "CREATE INDEX CONCURRENTLY IF NOT EXISTS" in ddl


def test_r25_never_touches_legacy_milestones_table():
    src = _PATH.read_text()
    code = src.split('"""', 2)[2]  # drop the docstring
    assert not re.search(r"\bmilestones\b", code), "089 must not touch the legacy milestones table"


def test_jev_calls_mode_vocabulary_matches_code():
    from v2 import jev_decisions as jd
    ddl = dict(M.NEW_TABLES)["jev_calls"]
    for m in jd.MODES:
        assert f"'{m}'" in ddl


def test_single_a_invariant_index():
    assert any("ux_raci_single_a" in d and "WHERE role = 'A'" in d and "UNIQUE" in d
               for d in M.NEW_TABLE_INDEXES)
    ddl = dict(M.NEW_TABLES)["raci_assignments"]
    assert "CHECK (role <> 'A' OR principal_kind = 'human')" in ddl


class _Bind:
    def __init__(self):
        self.sql = []

    def exec_driver_sql(self, sql):
        self.sql.append(sql)
        return types.SimpleNamespace(fetchone=lambda: None)


class _Ctx:
    def autocommit_block(self):
        import contextlib
        return contextlib.nullcontext()


def test_upgrade_order_lock_timeout_first_and_downgrade_reverses():
    bind = _Bind()
    op = types.SimpleNamespace(get_bind=lambda: bind, get_context=lambda: _Ctx())
    mod = _load(op)
    mod.upgrade()
    assert bind.sql[0].startswith("SET lock_timeout")
    creates = [s for s in bind.sql if "CREATE TABLE" in s]
    assert len(creates) == len(mod.NEW_TABLES)
    cic = [i for i, s in enumerate(bind.sql) if "CONCURRENTLY" in s and "CREATE" in s]
    st = [i for i, s in enumerate(bind.sql) if s.startswith("SET statement_timeout")]
    assert st and all(i > st[0] for i in cic)
    bind.sql.clear()
    mod.downgrade()
    drops = [s for s in bind.sql if s.startswith("DROP TABLE")]
    assert drops[0].endswith("jev_calls") and drops[-1].endswith("initiatives")
