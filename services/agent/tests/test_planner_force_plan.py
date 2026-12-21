"""planner_force_plan — force submit_plan on the planner's final round.

Live 2026-09-14: Example specs "don't execute" though the request is right —
the planner (Sonnet-5) loops its whole budget reading source, never calls
submit_plan, the pass returns empty ("Analysis produced no output"), the chain
walks to the next model which repeats it, and the milestone drops to partial
with ZERO execution (spec_0679d9: 41 planning rounds, 0 code changes).

These pin the pure decision: on the LAST round of a PLANNING pass that hasn't
submitted, with submit_plan wired, pin tool_choice to submit_plan — and NEVER in
any other case (healthy planner, non-planning stage, tool not wired).
"""
import importlib.util
import os

_P = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "v2", "agents", "planner_force_plan.py",
)
_spec = importlib.util.spec_from_file_location("planner_force_plan", _P)
_ffp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_ffp)

_TOOLS = ["read_file", "search_codebase", "submit_plan", "atlas_lookup"]


def _call(**kw):
    base = dict(
        task_type="planning", submit_tool_called=False,
        round_idx=13, max_rounds=14, tool_names=_TOOLS,
    )
    base.update(kw)
    return _ffp.should_force_submit_plan(**base)


def test_fires_on_last_planning_round_unsubmitted():
    assert _call() is True
    # exactly cap-1 is the last round (0-based)
    assert _call(round_idx=13, max_rounds=14) is True


def test_not_before_the_last_round():
    assert _call(round_idx=12, max_rounds=14) is False
    assert _call(round_idx=0, max_rounds=14) is False


def test_defensive_past_last_round_still_fires():
    # a loop that overran (round == max_rounds) must still force, not silently pass
    assert _call(round_idx=14, max_rounds=14) is True


def test_never_when_already_submitted():
    assert _call(submit_tool_called=True) is False


def test_never_for_non_planning_stage():
    for stage in ("analysis", "spec_gen", "discovery", "execution", ""):
        assert _call(task_type=stage) is False, stage


def test_never_when_submit_plan_not_wired():
    assert _call(tool_names=["read_file", "search_codebase"]) is False
    assert _call(tool_names=[]) is False
    assert _call(tool_names=None) is False


def test_never_with_nonpositive_cap():
    assert _call(max_rounds=0) is False
    assert _call(max_rounds=-1) is False


def test_fires_when_tool_budget_about_to_break_before_last_round():
    # fable 2026-09-14: a calls-bound spinner exhausts max_tool_calls and the loop
    # breaks at the round-top BEFORE the last round — so force on the budget edge.
    # margin is 8: 72 >= 80-8 fires even at round 5 of 14.
    assert _call(round_idx=5, max_rounds=14, total_tool_calls=72, max_tool_calls=80) is True
    assert _call(round_idx=5, max_rounds=14, total_tool_calls=80, max_tool_calls=80) is True


def test_not_fired_when_budget_has_headroom_and_not_last_round():
    assert _call(round_idx=5, max_rounds=14, total_tool_calls=60, max_tool_calls=80) is False


def test_budget_edge_still_respects_the_other_gates():
    # near the tool budget but already submitted / wrong stage / no tool → never
    assert _call(round_idx=5, total_tool_calls=79, max_tool_calls=80, submit_tool_called=True) is False
    assert _call(round_idx=5, total_tool_calls=79, max_tool_calls=80, task_type="analysis") is False
    assert _call(round_idx=5, total_tool_calls=79, max_tool_calls=80, tool_names=["read_file"]) is False


def test_tool_choice_shape_is_openai_named():
    tc = _ffp.SUBMIT_PLAN_TOOL_CHOICE
    assert tc["type"] == "function"
    assert tc["function"]["name"] == "submit_plan"
