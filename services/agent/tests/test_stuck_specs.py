"""test_stuck_specs — surface stuck specs before the 24h sweep."""
from __future__ import annotations

import sys
import types

import pytest

pytestmark = pytest.mark.unit

from v2 import stuck_specs as ss  # noqa: E402


class _Cur:
    def __init__(self, rows):
        self.rows = rows
        self.q = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params):
        self.q = (sql, params)

    def fetchall(self):
        return self.rows


def _install(monkeypatch, rows):
    cur = _Cur(rows)
    monkeypatch.setitem(sys.modules, "db", types.SimpleNamespace(get_cursor=lambda: cur))
    # stub v2.states so terminal set is deterministic + no heavy import
    monkeypatch.setitem(sys.modules, "v2.states",
                        types.SimpleNamespace(SPEC_TERMINAL=frozenset({"completed", "failed", "cancelled"})))
    return cur


def test_clamps(monkeypatch):
    cur = _install(monkeypatch, [])
    ss.scan_stuck_specs(stuck_hours=99999, limit=99999)
    _, params = cur.q
    assert params[1] == 720 and params[2] == 200


def test_lists_stuck_specs_with_by_state(monkeypatch):
    _install(monkeypatch, [
        {"total": 2, "id": "spec_1", "ref_code": "AB", "state": "executing",
         "user_message": "fix payment", "updated_at": None, "stuck_h": 9.4},
        {"total": 2, "id": "spec_2", "ref_code": "CD", "state": "pending_approval",
         "user_message": "add field", "updated_at": None, "stuck_h": 30.0},
    ])
    out = ss.scan_stuck_specs(6)
    assert out["ok"] is True and out["count"] == 2
    assert out["by_state"] == {"executing": 1, "pending_approval": 1}
    assert out["specs"][0]["stuck_hours"] == 9.4 and out["specs"][0]["state"] == "executing"


def test_never_raises_on_db_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "v2.states",
                        types.SimpleNamespace(SPEC_TERMINAL=frozenset({"completed"})))

    class _Boom:
        def get_cursor(self):
            raise RuntimeError("db down")
    monkeypatch.setitem(sys.modules, "db", _Boom())
    out = ss.scan_stuck_specs(6)
    assert out["ok"] is False and "error" in out
