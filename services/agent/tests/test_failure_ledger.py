"""test_failure_ledger.py — Squad self-backlog ledger pure logic + drift guard."""
from __future__ import annotations

import re
from pathlib import Path

from observability.failure_ledger import CAUSE_OWNER, classify_owner, score_row

_PIPELINE = Path(__file__).resolve().parent.parent / "v2" / "orchestration" / "spec_pipeline_v2.py"


def _classifier_cause_keys() -> set[str]:
    """Extract the cause keys from _CASCADE_CAUSE_PATTERNS by parsing the source
    (no import — avoids the heavy module). Drift guard."""
    src = _PIPELINE.read_text(encoding="utf-8")
    m = re.search(r"_CASCADE_CAUSE_PATTERNS.*?=\s*\((.*?)\n\)\n", src, re.S)
    blk = m.group(1) if m else ""
    return set(re.findall(r'\(\s*"([a-z_]+)"\s*,\s*\(', blk))


def test_cause_owner_covers_every_classifier_bucket():
    keys = _classifier_cause_keys()
    assert keys, "failed to parse classifier keys"
    missing = keys - set(CAUSE_OWNER)
    assert not missing, f"CAUSE_OWNER missing buckets (drift): {missing}"


def test_owner_classes_partition_correctly():
    assert classify_owner("planner_blocked") == ("planner", "squad")
    assert classify_owner("analyzer_empty") == ("analyzer", "squad")
    assert classify_owner("auth")[1] == "customer_env"
    assert classify_owner("clone")[1] == "customer_env"
    assert classify_owner("zombie_sweep")[1] == "infra"
    assert classify_owner("app_token")[1] == "infra"
    assert classify_owner("something_new") == ("unknown", "unknown")


def test_squad_backlog_is_only_squad_class():
    squad = [c for c, (_, cls) in CAUSE_OWNER.items() if cls == "squad"]
    # the Squad-fix backlog buckets — planner/analyzer/executor/workspace
    assert set(squad) == {
        "planner_blocked", "plan_hallucinated_files", "planner_summary_dirty",
        "redundant_clarification", "clarification_budget_exhausted",
        "analyzer_empty", "analyzer_gate_blocked", "verbatim_spec_violation",
        "executor_no_writes", "executor_docs_only",
        "workspace_state", "empty_completion", "schema_no_migration",
        "intent_coverage_miss", "low_quality_spec",
    }


def test_score_is_frequency_led_with_recency_and_cost():
    assert score_row(10, 0, 0) < score_row(20, 0, 0)          # frequency leads
    assert score_row(10, 10, 0) > score_row(10, 0, 0)         # recency boosts
    assert score_row(10, 0, 50_000) > score_row(10, 0, 0)     # cost nudges up


def test_sufficiency_floor_default_lowered_to_8(monkeypatch):
    # 2026-09-08: floor 30→8 so `sufficient` can actually be true at real traffic.
    from observability.failure_ledger import _sufficiency_floor
    monkeypatch.delenv("SQ_SELF_BACKLOG_FLOOR", raising=False)
    assert _sufficiency_floor() == 8
    monkeypatch.setenv("SQ_SELF_BACKLOG_FLOOR", "3")   # still env-overridable
    assert _sufficiency_floor() == 3


def test_quality_bucket_surfaces_partial_and_unverified(monkeypatch):
    """Half-done / unverified specs (no failure_cause row) surface as a read-only
    quality signal — counted, sampled, but kept OUT of the fix backlog."""
    import sys
    import types
    from contextlib import contextmanager

    class _Cur:
        def __init__(self):
            self._sql = ""

        def execute(self, sql, params=None):
            self._sql = sql

        def fetchall(self):
            if "partial_success" in self._sql:      # the quality query
                return [
                    {"state": "partial_success", "n_specs": 3,
                     "sample_specs": ["spec_a", "spec_b", None]},
                    {"state": "completed_unverified", "n_specs": 2,
                     "sample_specs": ["spec_c"]},
                ]
            return []                                # failure_cause + cost rows

    @contextmanager
    def _get_cursor():
        yield _Cur()

    fake_db = types.ModuleType("db")
    fake_db.get_cursor = _get_cursor
    monkeypatch.setitem(sys.modules, "db", fake_db)

    from observability.failure_ledger import build_ledger
    out = build_ledger(window_days=30)

    assert out["quality_specs"] == 5
    assert {q["state"]: q["n_specs"] for q in out["quality"]} == {
        "partial_success": 3, "completed_unverified": 2,
    }
    ps = next(q for q in out["quality"] if q["state"] == "partial_success")
    assert ps["sample_specs"] == ["spec_a", "spec_b"]   # None dropped
    # quality is a SIGNAL, never mixed into the auto-fix backlog (no Goodhart)
    assert out["backlog"] == []
    assert out["squad_specs"] == 0
