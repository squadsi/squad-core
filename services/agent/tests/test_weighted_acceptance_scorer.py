"""2026-10-17 — weighted, falsifiable acceptance score (replica-skill parity.py pattern).

Pure stdlib module → loaded directly by path (no v2 package chain, no stubs), so it runs
identically on local py3.9 and CI.
"""
from __future__ import annotations

import importlib.util
import os

_P = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                  "v2", "orchestration", "weighted_acceptance_scorer.py")
_spec = importlib.util.spec_from_file_location("weighted_acceptance_scorer_ut", _P)
M = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(M)


def test_infer_weight():
    assert M.infer_weight("The user must be able to log in") == "must"
    assert M.infer_weight("يجب أن يحفظ التوكن") == "must"      # default must
    assert M.infer_weight("The list should be sorted by date") == "should"
    assert M.infer_weight("يُفضّل عرض صورة") == "should"
    assert M.infer_weight("Optionally show an avatar") == "could"
    assert M.infer_weight("ميزة اختيارية: وضع ليلي") == "could"
    assert M.infer_weight("") == "must"


def _item(criterion, verdict, weight=None, verifiability=None):
    d = {"criterion": criterion, "verdict": verdict}
    if weight:
        d["weight"] = weight
    if verifiability:
        d["verifiability"] = verifiability
    return d


def test_all_delivered_is_complete_and_admit():
    items = [
        _item("must A", "delivered", "must", "falsifiable"),
        _item("must B", "delivered", "must", "falsifiable"),
    ]
    s = M.score_acceptance_matrix(items)
    assert s["weighted_pct"] == 100 and s["tier"] == "complete"
    assert s["recommendation"] == "admit"
    assert s["delivered"] == 2 and s["provable_delivered"] == 2
    assert s["must_total"] == 2 and s["must_delivered"] == 2 and s["must_missing"] == []


def test_must_dropped_recommends_partial():
    items = [
        _item("must A", "delivered", "must"),
        _item("must B", "dropped", "must"),
    ]
    s = M.score_acceptance_matrix(items)
    assert s["recommendation"] == "downgrade_partial"
    assert len(s["must_missing"]) == 1 and s["must_missing"][0]["verdict"] == "dropped"
    assert s["tier"] != "complete"  # a missing must can never be 'complete'


def test_not_planned_is_not_a_scorer_downgrade():
    # not_planned lowers the score but is NOT the scorer's downgrade trigger — it's
    # honest_completion's domain (+ the #585 unbuilt-trace suppression). fable R1.
    s = M.score_acceptance_matrix([_item("must X", "not_planned", "must")])
    assert s["recommendation"] == "admit"
    assert s["weighted_pct"] == 0 and s["must_missing"] == []


def test_partial_counts_half_and_weights_apply():
    # must(3) delivered + could(1) partial → (3*1 + 1*0.5) / (3+1) = 3.5/4 = 0.875
    items = [
        _item("must A", "delivered", "must"),
        _item("could B", "partial", "could"),
    ]
    s = M.score_acceptance_matrix(items)
    assert s["weighted_pct"] == 88  # round(0.875*100)
    assert s["recommendation"] == "admit"  # no must missing
    assert s["tier"] == "substantial"


def test_unverified_verdict_is_excluded_not_scored():
    # a pre-Z1 'unverified' criterion is unscorable → excluded from total + denominator
    items = [
        _item("A", "delivered", "must"),
        _item("B", "unverified", "must"),
        _item("C", "garbage-verdict", "must"),
    ]
    s = M.score_acceptance_matrix(items)
    assert s["total"] == 1 and s["weighted_pct"] == 100


def test_provable_vs_unprovable_split():
    items = [
        _item("A", "delivered", "must", "falsifiable"),
        _item("B", "delivered", "must", "none"),
    ]
    s = M.score_acceptance_matrix(items)
    assert s["delivered"] == 2
    assert s["provable_delivered"] == 1 and s["unprovable_delivered"] == 1


def test_weight_inferred_when_absent():
    # no explicit weight → inferred from text; "optional" → could(1)
    items = [_item("Optionally dark mode", "dropped")]
    s = M.score_acceptance_matrix(items)
    # a dropped COULD is not a must → no partial downgrade
    assert s["recommendation"] == "admit" and s["must_total"] == 0


def test_empty_is_safe():
    s = M.score_acceptance_matrix([])
    assert s["total"] == 0 and s["weighted_pct"] == 0 and s["recommendation"] == "admit"
    assert M.score_acceptance_matrix(None)["total"] == 0


def test_customer_line():
    s = M.score_acceptance_matrix([
        _item("A", "delivered", "must", "falsifiable"),
        _item("B", "dropped", "must"),
    ])
    ar = M.customer_line(s, "ar")
    assert "معايير القبول" in ar and "1/2" in ar and "معيار أساسي" in ar
    en = M.customer_line(s, "en")
    assert "Acceptance criteria" in en and "1/2 met" in en and "must-have" in en
    # nothing scorable → empty string (caller skips)
    assert M.customer_line(M.score_acceptance_matrix([]), "ar") == ""


def test_customer_line_with_redgreen_proof():
    # Slice 2: the spec-level red→green proof is surfaced in the line
    s = M.score_acceptance_matrix([_item("A", "delivered", "must"),
                                   _item("B", "delivered", "must")])
    ar = M.customer_line(s, "ar", {"proven": 2, "contradictory": 0})
    assert "2/2 مستوفاة" in ar and "2 مُثبَتة red→green" in ar
    en = M.customer_line(s, "en", {"proven": 1})
    assert "1 proven red→green" in en
    # a contradictory (broke an asserted behaviour) surfaces even on a clean spec
    c = M.customer_line(s, "en", {"proven": 0, "contradictory": 1})
    assert "broke (green→red)" in c
    # no proof dict → no proof clause
    assert "proven" not in M.customer_line(s, "en", None)
