"""test_ci_readback — QUALITY_PLAN P0.2 (CI-readback = the free independent oracle)."""
from __future__ import annotations

import sys
import types

import pytest

pytestmark = pytest.mark.unit

from v2 import ci_readback as cr  # noqa: E402


class _FakeCur:
    def __init__(self):
        self.executed = None
        self.rowcount = 1

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params):
        self.executed = (sql, params)


def _install_db(monkeypatch, cur):
    monkeypatch.setitem(sys.modules, "db", types.SimpleNamespace(get_cursor=lambda: cur))


def test_non_ci_workflow_ignored(monkeypatch):
    cur = _FakeCur(); _install_db(monkeypatch, cur)
    assert cr.record_ci_result("squadcode/x", "Deploy", "success") == 0
    assert cur.executed is None


def test_unknown_conclusion_ignored(monkeypatch):
    cur = _FakeCur(); _install_db(monkeypatch, cur)
    assert cr.record_ci_result("squadcode/x", "CI", "in_progress") == 0
    assert cur.executed is None


def test_empty_branch_ignored():
    assert cr.record_ci_result("", "CI", "success") == 0


def test_ci_result_stamps_milestone(monkeypatch):
    cur = _FakeCur(); _install_db(monkeypatch, cur)
    for concl in ("success", "failure"):
        cur.executed = None
        n = cr.record_ci_result("squadcode/spec_1", "CI", concl, "http://x")
        assert n == 1
        sql, params = cur.executed
        assert "UPDATE milestones" in sql and "pr_branch = %s" in sql
        assert params[1] == "squadcode/spec_1"
        assert f'"ci_conclusion": "{concl}"' in params[0]


def test_never_raises_on_db_error(monkeypatch):
    class _Boom:
        def get_cursor(self):
            raise RuntimeError("db down")
    monkeypatch.setitem(sys.modules, "db", _Boom())
    assert cr.record_ci_result("squadcode/x", "CI", "failure") == 0
