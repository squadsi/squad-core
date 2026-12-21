"""test_gold_set — QUALITY_PLAN P0.3 (intent gold-set candidate assembly)."""
from __future__ import annotations

import sys
import types

import pytest

pytestmark = pytest.mark.unit

from v2 import gold_set as gs  # noqa: E402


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
    return cur


def test_clamps_window_and_limit(monkeypatch):
    cur = _install(monkeypatch, [])
    gs.assemble_intent_gold_candidates(window_days=99999, limit=99999)
    _, params = cur.q
    assert params[0] == 365 and params[1] == 500


def test_assembles_revised_spec_candidates(monkeypatch):
    rows = [{"id": "spec_1", "ref_code": "AB12", "user_message": "add rate field",
             "reopen_reason": "customer_revise", "reopen_feedback": "no, on leads page",
             "created_at": None, "updated_at": None}]
    _install(monkeypatch, rows)
    out = gs.assemble_intent_gold_candidates()
    assert out["count"] == 1 and out["ok"] is True
    c = out["candidates"][0]
    assert c["spec_id"] == "spec_1" and c["request"] == "add rate field"
    assert c["reopen_feedback"] == "no, on leads page" and c["label"] is None


def test_never_raises_on_db_error(monkeypatch):
    class _Boom:
        def get_cursor(self):
            raise RuntimeError("db down")
    monkeypatch.setitem(sys.modules, "db", _Boom())
    out = gs.assemble_intent_gold_candidates()
    assert out["ok"] is False and "error" in out
