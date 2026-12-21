"""test_corrective_planner_feedback — SQUAD_LINE_AUDIT Subsystem 3 #3.

"Corrective retry feedback never reaches the planner → 3 blind replays." The
prior attempt's failure was ALREADY persisted to milestone.data.plan_error (by
_write_milestone_plan), but _plan_milestone only READ it to decide the resume
short-circuit — it never fed it back to the planner LLM, so the planner replayed
the same wrong plan up to 3×. This wires the persisted failure into the planner
context as a corrective directive, and clears the stale marker on success so a
later recovery re-plan doesn't resurrect a resolved failure.

Source-level assertions (the function is a 2400-LOC async god-fn; the behaviour
lives in two small, testable seams).
"""
import pathlib

_SP = (pathlib.Path(__file__).resolve().parents[1]
       / "v2" / "orchestration" / "spec_pipeline.py")
SRC = _SP.read_text()


def _seg(anchor: str, span: int = 2500) -> str:
    i = SRC.find(anchor)
    assert i != -1, f"anchor not found: {anchor}"
    return SRC[i:i + span]


# ── FEED: the planner sees the prior plan failure on retry ───────────────────
def test_planner_context_gets_prior_failure_on_retry():
    seg = _seg("planner_context = _build_analyzer_context(")
    # reuses the ALREADY-persisted plan_error (+ blocked_reason fallback)
    assert "_prior_plan_fail = _existing_plan_error" in seg
    assert '_ms_data.get("blocked_reason")' in seg
    # injected as a corrective directive — the composition itself moved into
    # contract_redo (2026-09-06: a gate redo must be PREPENDED to survive
    # unified.py's SQ_PLAN_CONTEXT_CHARS clip, and spec_pipeline.py is frozen)
    # 2026-11-09: composed by planner_protected.compose (OFF = this exact contract_redo fold)
    assert "_ppc.compose(" in seg and "prior_fail=_prior_plan_fail" in seg
    import inspect

    from v2.orchestration import contract_redo as cr
    body = inspect.getsource(cr.planner_prior_failure_context) + cr.GENERIC_PLAN_FAILURE_BLOCK
    assert "YOUR PREVIOUS PLAN ATTEMPT" in body
    # names the two concrete failure modes (invented paths / empty plan)
    assert "read the real files first" in body or "atlas_lookup" in body
    assert "NO_CHANGES_NEEDED" in body and "BLOCKED" in body


def test_injection_only_fires_when_a_prior_error_exists():
    # attempt 1 has no plan_error → byte-identical to before (guarded by `if`)
    seg = _seg("planner_context = _build_analyzer_context(")
    assert "if _prior_plan_fail:" in seg


# ── PERSIST hygiene: a clean plan clears the stale failure markers ───────────
def test_clean_plan_clears_stale_failure_markers():
    seg = _seg("def _write_milestone_plan", span=4000)
    assert "if not (error or blocked):" in seg
    assert 'data_patch["plan_error"] = ""' in seg
    assert 'data_patch["planner_blocked"] = False' in seg
    assert 'data_patch["blocked_reason"] = ""' in seg
    # scoped to plan keys — must NOT wipe the shared last_error
    clear_block = seg[seg.find("if not (error or blocked):"):
                      seg.find("if not (error or blocked):") + 600]
    assert 'data_patch["last_error"] = ""' not in clear_block


def test_resume_short_circuit_still_reads_plan_error():
    # the existing short-circuit contract the feed relies on: a milestone with a
    # plan_error does NOT skip re-planning (so the injector runs).
    seg = _seg("_existing_plan_error", span=1200)
    assert 'if _existing_plan and not _existing_plan_error:' in seg
