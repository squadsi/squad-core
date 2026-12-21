"""test_write_guard_monitor — QUALITY_PLAN W1c + P0.5 (complete-but-partial)."""
from __future__ import annotations

import sys
import types

import pytest

pytestmark = pytest.mark.unit

from v2 import write_guard_monitor as wgm  # noqa: E402


class _Cur:
    """Returns queued fetchall() results in call order."""
    def __init__(self, results):
        self.results = list(results)
        self.i = -1

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params):
        self.i += 1

    def fetchall(self):
        return self.results[self.i] if 0 <= self.i < len(self.results) else []


def _install(monkeypatch, results):
    monkeypatch.setitem(sys.modules, "db",
                        types.SimpleNamespace(get_cursor=lambda: _Cur(results)))


def test_clean_scan(monkeypatch):
    _install(monkeypatch, [[], [], []])
    out = wgm.scan_write_guard_invariants(7)
    assert out["ok"] is True and out["total_violations"] == 0
    assert out["complete_but_partial"] == {"count": 0, "sample": []}


def test_counts_all_three_invariants(monkeypatch):
    _install(monkeypatch, [
        [{"total": 2, "id": "spec_a"}, {"total": 2, "id": "spec_b"}],   # completed_without_pr
        [{"total": 1, "id": "ms_err"}],                                  # complete_with_error
        [{"total": 3, "id": "ms_partial"}],                             # complete_but_partial
    ])
    out = wgm.scan_write_guard_invariants(7)
    assert out["completed_without_pr"]["count"] == 2
    assert out["complete_with_error"]["count"] == 1
    assert out["complete_but_partial"]["count"] == 3
    assert out["total_violations"] == 6
    assert out["complete_but_partial"]["sample"] == [{"milestone_id": "ms_partial"}]


def test_never_raises_on_db_error(monkeypatch):
    class _Boom:
        def get_cursor(self):
            raise RuntimeError("db down")
    monkeypatch.setitem(sys.modules, "db", _Boom())
    out = wgm.scan_write_guard_invariants(7)
    assert out["ok"] is False and "error" in out


def test_query_never_references_nonexistent_spec_pr_url():
    """Regression: the specs table has NO pr_url column — referencing it errors
    the whole scan on prod (caught live 2026-07-04)."""
    import pathlib
    src = pathlib.Path(wgm.__file__).read_text()
    assert "s.pr_url" not in src
