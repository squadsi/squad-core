"""P3-T3: build_repair_feedback weaves in contract-richness guidance
(WARN-severity, optional) without changing its existing shape when no
richness violations are supplied. Pure, no DB.
"""
from __future__ import annotations

from v2.validators.repair import build_repair_feedback
from v2.validators.spec_contract import contract_richness_violations


def test_feedback_includes_richness_section():
    rv = contract_richness_violations({"contracts": [
        {"id": "thin", "type": "http_api",
         "endpoint": {"method": "GET", "path": "/x"}},
    ]})
    assert rv, "a hollow contract should yield richness violations"
    fb = build_repair_feedback([], {}, rv)
    assert "thin" in fb            # names the offending contract
    assert "THIN" in fb            # the enrich section header
    assert 'type:"any"' in fb or "type:\"any\"" in fb  # the concrete fix
    assert "Re-emit the COMPLETE spec." in fb  # final instruction preserved


def test_feedback_without_richness_unchanged():
    fb = build_repair_feedback([], {})
    assert "THIN" not in fb        # no richness section when none supplied
    assert "Re-emit the COMPLETE spec." in fb


def test_feedback_richness_none_is_noop():
    fb = build_repair_feedback([], {}, None)
    assert "THIN" not in fb
