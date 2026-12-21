"""test_redgreen_apply.py — `apply` mode for the red→green behavioral proof.

Founder-approved 2026-07-02. Apply = PERSIST + SURFACE, never auto-block:
the probe's verdict is merged into spec.analysis['redgreen'] and only a
CONTRADICTORY verdict (green→red) pages the operator. The hard gate stays
reserved for a future `strict` mode.

Covers: the pure persist-shape helpers (proof_summary /
merge_redgreen_into_analysis), the ops message template, and source-pins
that the pipeline wiring acts on `apply` OFF the todo/finalize path.
"""
from __future__ import annotations

import inspect

from v2.behavioral_redgreen import (
    CONFIRMED,
    CONTRADICTORY,
    BehavioralProof,
    merge_redgreen_into_analysis,
    proof_summary,
)


def _proof(verdict: str = CONFIRMED, **kw) -> BehavioralProof:
    return BehavioralProof(
        verdict=verdict, confirmed=(verdict == CONFIRMED),
        old_passed=kw.get("old_passed"), new_passed=kw.get("new_passed"),
        framework=kw.get("framework", "pytest"),
        test_command=kw.get("test_command", "pytest -x"),
        test_path=kw.get("test_path", "tests/test_focus.py"),
        detail=kw.get("detail", ""),
    )


# ── proof_summary ────────────────────────────────────────────────────────

def test_proof_summary_is_json_safe_and_complete():
    s = proof_summary(_proof(CONFIRMED, old_passed=False, new_passed=True))
    assert s["verdict"] == CONFIRMED and s["confirmed"] is True
    assert s["old_passed"] is False and s["new_passed"] is True
    assert s["framework"] == "pytest" and s["test_path"] == "tests/test_focus.py"
    import json
    json.dumps(s)  # must not raise


def test_proof_summary_caps_detail():
    s = proof_summary(_proof(detail="x" * 5000))
    assert len(s["detail"]) == 400


# ── merge_redgreen_into_analysis (shallow-jsonb-merge safety) ────────────

def test_merge_starts_fresh_map():
    patch = merge_redgreen_into_analysis(None, 0, {"verdict": CONFIRMED})
    assert patch == {"redgreen": {"0": {"verdict": CONFIRMED}}}


def test_merge_preserves_sibling_todo_verdicts():
    # spec.analysis || patch replaces the WHOLE redgreen key — the helper
    # must therefore carry todo 0's verdict when todo 1 lands.
    existing = {"other_key": 1, "redgreen": {"0": {"verdict": CONFIRMED}}}
    patch = merge_redgreen_into_analysis(existing, 1, {"verdict": CONTRADICTORY})
    assert patch["redgreen"]["0"] == {"verdict": CONFIRMED}
    assert patch["redgreen"]["1"] == {"verdict": CONTRADICTORY}
    # partial update: other analysis keys are left to the SQL-side merge
    assert "other_key" not in patch


def test_merge_survives_corrupt_shapes():
    assert merge_redgreen_into_analysis("not-a-dict", 2, {"v": 1}) == {
        "redgreen": {"2": {"v": 1}}
    }
    assert merge_redgreen_into_analysis({"redgreen": "bogus"}, 0, {"v": 1}) == {
        "redgreen": {"0": {"v": 1}}
    }


def test_merge_same_todo_overwrites():
    existing = {"redgreen": {"0": {"verdict": "inconclusive"}}}
    patch = merge_redgreen_into_analysis(existing, 0, {"verdict": CONFIRMED})
    assert patch["redgreen"]["0"] == {"verdict": CONFIRMED}


# ── ops message template ─────────────────────────────────────────────────

def test_ops_format_has_redgreen_contradictory_template():
    from ops_notify import OpsEvent, _format
    msg = _format(OpsEvent(
        event_type="redgreen_contradictory",
        spec_id="spec_abcdef1234567890",
        reason="todo 1: focused test PASSED at the parent commit and FAILED after the change",
    ))
    assert "CONTRADICTORY" in msg
    assert "spec_abcdef" in msg or "abcdef" in msg
    assert "PASSED at the parent" in msg


# ── pipeline wiring (source pins — module import is heavy) ───────────────

def _pipeline_src() -> str:
    import v2.orchestration.spec_pipeline_v2 as sp
    return inspect.getsource(sp)
