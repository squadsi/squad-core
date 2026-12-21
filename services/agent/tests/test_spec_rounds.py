"""Tests for the per-spec round accounting + wasted-round estimate
(api/admin_spec_timeline.summarize_rounds).

Waste model under test: a stage needs ONE clean pass. Rounds of the first
successful run are useful; everything else on that stage (failed runs +
re-runs after the first success) is wasted rework.
"""
from api.admin_spec_timeline import summarize_rounds

CAPS = {"planning": 14, "analysis": 20, "execution": 40}


def _cap(stage):
    return CAPS.get(stage)


def test_retries_and_failures_are_wasted():
    # planning: fail(14, cap-hit), fail(14, cap-hit), success(9). analysis: success(12).
    recs = [
        {"stage": "planning", "rounds": 14, "ok": False},
        {"stage": "planning", "rounds": 14, "ok": False},
        {"stage": "planning", "rounds": 9, "ok": True},
        {"stage": "analysis", "rounds": 12, "ok": True},
    ]
    out = summarize_rounds(recs, _cap)
    pl = next(s for s in out["by_stage"] if s["stage"] == "planning")
    an = next(s for s in out["by_stage"] if s["stage"] == "analysis")
    assert (pl["total_rounds"], pl["useful_rounds"], pl["wasted_rounds"]) == (37, 9, 28)
    assert pl["failed_runs"] == 2 and pl["retries"] == 2 and pl["cap_hits"] == 2
    assert (an["useful_rounds"], an["wasted_rounds"]) == (12, 0)
    assert out["totals"] == {
        "agentic_rounds": 49, "useful_rounds": 21, "wasted_rounds": 28, "waste_pct": 57.1,
    }
    assert out["worst_stage"].startswith("planning: 28 wasted")


def test_single_clean_pass_has_zero_waste():
    recs = [{"stage": "analysis", "rounds": 8, "ok": True}]
    out = summarize_rounds(recs, _cap)
    assert out["totals"]["wasted_rounds"] == 0
    assert out["worst_stage"] is None


def test_no_success_counts_as_failed_not_wasted():
    # A stage that never succeeded genuinely failed — its rounds are 'spent'
    # (failed_rounds) but not 'wasted rework' (there was no good pass to repeat).
    recs = [
        {"stage": "planning", "rounds": 14, "ok": False},
        {"stage": "planning", "rounds": 14, "ok": False},
    ]
    out = summarize_rounds(recs, _cap)
    p = out["by_stage"][0]
    assert p["had_success"] is False
    assert p["wasted_rounds"] == 0 and p["failed_rounds"] == 28
    assert out["totals"]["wasted_rounds"] == 0


def test_execution_stage_is_aggregated_like_reasoning():
    # claude_runner now emits kind='agentic_run' rows with task_type='execution'
    # (one per todo's executor loop), so the report must aggregate the
    # 'execution' stage identically to analysis/planning. NOTE: the model is
    # not yet todo-aware — two SUCCESSFUL execution runs (two different todos)
    # are still scored as one-useful + one-rework here. That over-count is a
    # known follow-up; this test pins the current, consistent behaviour so a
    # future todo-aware fix is a deliberate, visible change.
    recs = [
        {"stage": "execution", "rounds": 18, "ok": True},   # todo A
        {"stage": "execution", "rounds": 22, "ok": True},   # todo B (counted as rework today)
        {"stage": "analysis", "rounds": 10, "ok": True},
    ]
    out = summarize_rounds(recs, _cap)
    ex = next(s for s in out["by_stage"] if s["stage"] == "execution")
    assert (ex["total_rounds"], ex["useful_rounds"], ex["wasted_rounds"]) == (40, 18, 22)
    assert ex["retries"] == 1 and ex["cap_hits"] == 0 and ex["had_success"] is True


def test_cap_hits_track_current_effective_cap():
    # cap_hit reflects the CURRENT ops cap, so lowering the cap in ops shows
    # up immediately as thrash on historical runs that hit the old ceiling.
    recs = [{"stage": "planning", "rounds": 10, "ok": True}]
    assert summarize_rounds(recs, lambda s: 10)["by_stage"][0]["cap_hits"] == 1
    assert summarize_rounds(recs, lambda s: 20)["by_stage"][0]["cap_hits"] == 0
