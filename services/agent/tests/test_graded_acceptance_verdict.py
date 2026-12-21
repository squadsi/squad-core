"""Graded, reason-tiered acceptance verdict (LLM-as-a-Verifier granularity
principle, deterministic/$0). The persisted verdict now carries a score + tier
counts, and finalize enforces by TIER instead of one boolean — cutting the
false-positive rate that blocked the acceptance-gate flip:
  tier-1 no_files_changed (~0 FP) always blocks;
  tier-2 criteria_absent only at ≥2 absent OR score<0.5 across ≥2 graded;
  semantic/unverifiable/pass never block.
"""
from v2.feature_acceptance import acceptance_shadow

_GRADED_KEYS = {"ok", "reason", "detail", "score", "verified_n",
                "failed_n", "unverifiable_n", "failed_criteria"}


# ── the persisted verdict is graded on every path ─────────────────────────
def test_verdict_is_graded_shape_on_all_paths():
    for crit, files in [(["x"], []), ([], ["a.py"]), (["do a thing"], ["a.py"])]:
        v = acceptance_shadow(crit, files)
        assert _GRADED_KEYS <= set(v), f"missing graded keys for {crit},{files}"
        assert isinstance(v["score"], float)


def test_tier1_no_files_changed_shape():
    v = acceptance_shadow(["Endpoint returns 200", "Shows a toast"], [], [])
    assert v["ok"] is False and v["reason"] == "no_files_changed"
    assert v["failed_n"] == 2 and v["score"] == 0.0
    assert v["failed_criteria"] == ["Endpoint returns 200", "Shows a toast"]


def test_no_criteria_passes_with_full_score():
    v = acceptance_shadow([], [])
    assert v["ok"] is True and v["reason"] == "no_criteria" and v["score"] == 1.0
