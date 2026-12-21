"""Tests for the latency ops metric (A+++ 3.4).

Pins the pure summarization semantics (nearest-rank percentiles, the
where-did-the-time-go shares with deterministic ordering) and the wiring
invariant — the router must be mounted in main.py.

Runnable:
  - pytest services/agent/tests/test_admin_latency.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from api.admin_latency import ONE_TODO_TARGET_MIN, percentiles, stage_shares  # noqa: E402

# ── percentiles (pure) ───────────────────────────────────────────────────


def test_empty_is_none():
    assert percentiles([]) is None
    assert percentiles([-5.0]) is None


def test_single_value_is_both_percentiles():
    assert percentiles([7.0]) == {"n": 1, "p50": 7.0, "p90": 7.0}


def test_nearest_rank():
    p = percentiles([float(v) for v in range(1, 11)])
    assert p == {"n": 10, "p50": 5.0, "p90": 9.0}


# ── stage_shares (pure) ──────────────────────────────────────────────────


def test_shares_sum_and_order_largest_first():
    rows = stage_shares({"planning": 90_000.0, "execution": 210_000.0,
                         "routing": 0.0})
    assert [r["stage"] for r in rows] == ["execution", "planning"]  # 0 dropped
    assert rows[0]["minutes"] == 3.5 and rows[0]["share_pct"] == 70.0
    assert rows[1]["share_pct"] == 30.0


def test_shares_deterministic_tiebreak_on_name():
    rows = stage_shares({"b_stage": 60_000.0, "a_stage": 60_000.0})
    assert [r["stage"] for r in rows] == ["a_stage", "b_stage"]


def test_all_zero_stages_yield_empty_bar():
    assert stage_shares({"planning": 0.0}) == []


# ── published target + wiring invariants ─────────────────────────────────


def test_metric_12_target_is_twelve_minutes():
    """Scoreboard metric 12 (A+++ §8) — changing the published target is a
    plan decision, not a drive-by edit."""
    assert ONE_TODO_TARGET_MIN == 12.0


def test_router_is_mounted_in_main():
    """Mounted through router_registry (squad-core: main.py mounts every core router from it)."""
    import pathlib
    src = (pathlib.Path(__file__).resolve().parents[1] / "router_registry.py").read_text(encoding="utf-8")
    assert "api.admin_latency:router" in src
