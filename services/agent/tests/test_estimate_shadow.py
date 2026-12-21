"""Tests for the pre-approval estimate shadow (A+++ 5.2, Track ③).

Pins the honesty rails BEFORE anything renders: the estimate is a range with
its sample size and basis; a thin tenant sample falls back to the fleet
(labeled); flag-off computes nothing; and NOTHING in the shadow path may
raise into the approval flow.

Runnable:
  - pytest services/agent/tests/test_estimate_shadow.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from v2.orchestration import estimate_shadow as es  # noqa: E402

# ── summarize_cents (pure) ───────────────────────────────────────────────


def test_empty_and_nonpositive_values_summarize_to_none():
    assert es.summarize_cents([]) is None
    assert es.summarize_cents([0, -3.0]) is None


def test_single_value_is_both_percentiles():
    s = es.summarize_cents([210.0])
    assert s == {"sample_n": 1, "p50_cents": 210.0, "p90_cents": 210.0}


def test_nearest_rank_percentiles():
    s = es.summarize_cents([float(v) for v in range(1, 11)])  # 1..10
    assert s["sample_n"] == 10
    assert s["p50_cents"] == 5.0    # ceil(0.5*10)=5th
    assert s["p90_cents"] == 9.0    # ceil(0.9*10)=9th


# ── compute_estimate basis selection ─────────────────────────────────────


def test_tenant_basis_when_sample_sufficient(monkeypatch):
    def fake_hist(scope_class, tenant_id):
        return [100.0] * 7 if tenant_id else [999.0] * 50
    monkeypatch.setattr(es, "_historical_spec_cents", fake_hist)
    r = es.compute_estimate("bug", "t1")
    assert r["basis"] == "tenant" and r["sample_n"] == 7
    assert r["p50_cents"] == 100.0


def test_fleet_fallback_below_min_sample(monkeypatch):
    def fake_hist(scope_class, tenant_id):
        return [100.0] * 3 if tenant_id else [200.0] * 40
    monkeypatch.setattr(es, "_historical_spec_cents", fake_hist)
    r = es.compute_estimate("bug", "t1")
    assert r["basis"] == "fleet" and r["sample_n"] == 40


def test_basis_none_when_no_data_anywhere(monkeypatch):
    monkeypatch.setattr(es, "_historical_spec_cents", lambda sc, t: [])
    r = es.compute_estimate("feature", "t1")
    assert r == {"basis": "none", "sample_n": 0,
                 "p50_cents": None, "p90_cents": None}


# ── log_for_spec chokepoint ──────────────────────────────────────────────


def test_flag_off_computes_nothing(monkeypatch):
    monkeypatch.setattr(es, "is_on", lambda *a, **k: False)
    monkeypatch.setattr(es, "_session_scope_class",
                        lambda sid: (_ for _ in ()).throw(AssertionError(
                            "flag-off must not touch the DB")))
    assert es.log_for_spec("spec1", "sess1", "t1") is None


def test_shadow_payload_carries_basis_sample_and_cap(monkeypatch):
    monkeypatch.setattr(es, "is_on", lambda *a, **k: True)
    monkeypatch.setattr(es, "_session_scope_class", lambda sid: "bug")
    monkeypatch.setattr(es, "_tenant_cap_cents", lambda t: 1500)
    monkeypatch.setattr(es, "_historical_spec_cents",
                        lambda sc, t: [210.0] * 8 if t else [999.0])
    p = es.log_for_spec("spec1", "sess1", "t1")
    assert p["basis"] == "tenant" and p["sample_n"] == 8
    assert p["cap_cents"] == 1500 and p["scope_class"] == "bug"
    assert p["p50_cents"] == 210.0 and p["p90_cents"] == 210.0


def test_never_raises_into_the_approval_path(monkeypatch):
    monkeypatch.setattr(es, "is_on", lambda *a, **k: True)
    monkeypatch.setattr(es, "_session_scope_class",
                        lambda sid: (_ for _ in ()).throw(RuntimeError("db down")))
    assert es.log_for_spec("spec1", "sess1", "t1") is None  # swallowed + logged


# ── wiring invariant ─────────────────────────────────────────────────────


def test_spec_bundle_chokepoint_calls_the_shadow():
    """2026-07-22 fix: the hook lives in persist_spec_bundle — the ONE site
    every spec creation crosses (the old orchestrator hook covered one of
    three transition paths and emitted nothing for 7 days). Pinned as a
    source invariant, not a line number."""
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    spec_src = open(os.path.join(root, "v2/spec.py"), encoding="utf-8").read()
    assert "estimate_shadow import log_for_spec" in spec_src
    # And the old single-path hook must STAY dead — reintroducing it would
    # double-log specs on that path.
    orch = open(os.path.join(root, "v2/orchestration/spec_orchestrator.py"),
                encoding="utf-8").read()
    assert "estimate_shadow import log_for_spec" not in orch
