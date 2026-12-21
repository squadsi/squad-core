"""Tests for the independent critic gate (S1 — pure proof reader + shadow scan).

The critic demands a real RED→GREEN before it calls a `completed` spec PROVEN;
a weak positive (new passes, no RED baseline) or an inconclusive probe is NOT
proof. These pin that bar + the shadow divergence measurement.
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from v2 import critic_gate as cg  # noqa: E402

# redgreen rows keyed by todo idx, as stored on spec.analysis.redgreen
_PROVEN = {"0": {"old_passed": False, "new_passed": True}}          # RED→GREEN
_INCONCLUSIVE = {"0": {"old_passed": None, "new_passed": None, "proof_tier": "unverified"}}
_WEAK = {"0": {"old_passed": None, "new_passed": True}}             # new passes, no RED baseline
_BROKE = {"0": {"old_passed": True, "new_passed": False}}           # green→red
_MIX = {"0": {"old_passed": None, "new_passed": None}, "1": {"old_passed": False, "new_passed": True}}


def test_proven_redgreen_is_confirmed():
    assert cg.critic_verdict(_PROVEN)["verdict"] == "confirmed"
    assert cg.critic_verdict(_MIX)["verdict"] == "confirmed"      # ≥1 proven


def test_inconclusive_and_weak_are_unverified():
    assert cg.critic_verdict(_INCONCLUSIVE)["verdict"] == "unverified"
    assert cg.critic_verdict(_WEAK)["verdict"] == "unverified"    # weak positive ≠ proof
    assert cg.critic_verdict(None)["verdict"] == "unverified"
    assert cg.critic_verdict({})["verdict"] == "unverified"


def test_contradictory_is_refuted():
    assert cg.critic_verdict(_BROKE)["verdict"] == "refuted"
    # refuted beats proven
    both = {"0": {"old_passed": False, "new_passed": True}, "1": {"old_passed": True, "new_passed": False}}
    assert cg.critic_verdict(both)["verdict"] == "refuted"


def test_divergence_flags_the_gap():
    assert cg.divergence("completed", cg.critic_verdict(_PROVEN)) == "completed_proven"
    assert cg.divergence("completed", cg.critic_verdict(_INCONCLUSIVE)) == "completed_unproven"  # THE gap
    assert cg.divergence("completed_unverified", cg.critic_verdict(_INCONCLUSIVE)) == "already_flagged_unverified"
    assert cg.divergence("partial_success", cg.critic_verdict(_PROVEN)) == "not_clean"
    assert cg.divergence("completed", cg.critic_verdict(_BROKE)) == "refuted"


def test_shadow_scan_headline():
    specs = [
        {"id": "a", "state": "completed", "analysis": {"redgreen": _PROVEN}},
        {"id": "b", "state": "completed", "analysis": {"redgreen": _INCONCLUSIVE}},
        {"id": "c", "state": "completed", "analysis": {"redgreen": _WEAK}},
        {"id": "d", "state": "completed_unverified", "analysis": {"redgreen": _INCONCLUSIVE}},
        {"id": "e", "state": "partial_success", "analysis": {}},
    ]
    rep = cg.shadow_scan(specs)
    assert rep["completed"] == 3
    assert rep["completed_proven"] == 1
    assert rep["completed_unproven"] == 2
    assert rep["proven_rate"] == round(1 / 3, 3)
    assert rep["tally"]["completed_unproven"] == 2
    assert rep["tally"]["already_flagged_unverified"] == 1


def test_scan_tolerates_json_string_analysis():
    specs = [{"id": "a", "state": "completed", "analysis": '{"redgreen": {"0": {"old_passed": false, "new_passed": true}}}'}]
    rep = cg.shadow_scan(specs)
    assert rep["completed_proven"] == 1


# ── S3: the bind (downgrade decision) ─────────────────────────────────────
def test_final_state_shadow_flags_but_does_not_apply():
    d = cg.critic_final_state("completed", _INCONCLUSIVE, mode="shadow")
    assert d["would_downgrade"] is True and d["applied"] is False
    assert d["new_state"] == "completed"              # byte-for-byte unchanged


def test_final_state_on_applies_downgrade():
    d = cg.critic_final_state("completed", _INCONCLUSIVE, mode="on")
    assert d["applied"] is True and d["new_state"] == "completed_unverified"


def test_final_state_proven_never_downgrades():
    for m in ("shadow", "on"):
        d = cg.critic_final_state("completed", _PROVEN, mode=m)
        assert d["would_downgrade"] is False and d["new_state"] == "completed"


def test_final_state_never_touches_non_completed():
    for st in ("partial_success", "failed", "no_changes_needed", "completed_unverified"):
        d = cg.critic_final_state(st, _INCONCLUSIVE, mode="on")
        assert d["would_downgrade"] is False and d["new_state"] == st


def test_s3_wired_into_finalize():
    p = os.path.join(os.path.dirname(__file__), "..", "v2", "orchestration", "spec_pipeline_v2.py")
    src = open(p, encoding="utf-8").read()
    assert "critic_gate" in src and "finalize_decision(" in src
