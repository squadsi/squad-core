"""Tests for shadow-stream liveness (2026-07-22 — silence made loud).

Pins: bump upserts a DB-backed record any process can read; read_all is pure
over feature_flags rows; the flag-state report exposes shadow_streams with an
explicit None for a stream that has NEVER emitted (the exact failure mode
that burned a 7-day window); liveness rows never leak into other_flags.

Runnable:
  - pytest services/agent/tests/test_shadow_liveness.py
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from api.admin_flag_state import build_flag_state_report  # noqa: E402
from flags import shadow_liveness as sl  # noqa: E402


def test_bump_upserts_count_and_timestamp(monkeypatch):
    stored = {}

    class FakeFS:
        @staticmethod
        def get(key, **kw):
            return stored.get(key)

        @staticmethod
        def set_flag(key, *, value, **kw):
            stored[key] = value

    monkeypatch.setitem(sys.modules, "flags", type(sys)("flags"))
    sys.modules["flags"].service = FakeFS
    sl.bump("estimate_shadow")
    sl.bump("estimate_shadow")
    rec = json.loads(stored["shadow_liveness:estimate_shadow"])
    assert rec["count"] == 2 and rec["last_event_at"]


def test_bump_never_raises(monkeypatch):
    bad = type(sys)("flags")
    bad.service = None  # attribute access explodes
    monkeypatch.setitem(sys.modules, "flags", bad)
    sl.bump("todo_disjointness")  # must not raise


def test_read_all_is_pure_and_tolerant():
    rows = [
        {"key": "shadow_liveness:estimate_shadow",
         "value": '{"count": 3, "last_event_at": "2026-07-22T10:00:00+00:00"}'},
        {"key": "shadow_liveness:broken", "value": "not-json"},
        {"key": "executor_compaction", "value": "true"},
    ]
    out = sl.read_all(rows)
    assert out["estimate_shadow"]["count"] == 3
    assert out["broken"] is None
    assert "executor_compaction" not in out


def test_flag_state_report_surfaces_streams_and_hides_rows():
    rows = [
        {"key": "shadow_liveness:todo_disjointness",
         "value": '{"count": 5, "last_event_at": "2026-07-22T10:00:00+00:00"}',
         "scope": "global", "scope_id": "", "updated_at": None,
         "expires_at": None},
    ]
    report = build_flag_state_report(rows, {})
    assert report["shadow_streams"]["todo_disjointness"]["count"] == 5
    # A stream that never emitted is an explicit, loud None — not absent.
    assert report["shadow_streams"]["estimate_shadow"] is None
    # Liveness rows are bookkeeping, not flags — never listed as other_flags.
    assert all(not f["flag"].startswith("shadow_liveness:")
               for f in report["other_flags"])
