"""planner_force_plan.should_defer_budget_break — close the tool-budget-break
leak that no fixed margin can.

Live: a PLANNING pass that reads source for its whole budget and never calls
submit_plan returns "Analysis produced no output" with ZERO execution — the #1
residual "doesn't execute" class (spec_48727b8778f146a7, 2026-09-15, FAILED,
14 planning rounds, zero code). `should_force_submit_plan`'s `budget_near` clause
tries to force a plan before the round-top tool-budget break, but it uses a FIXED
8-call margin. The engine's round loop has NO per-round tool-call cap, so a single
parallel read batch LARGER than the margin jumps `total_tool_calls` from below the
window straight past `max_tool_calls`: the loop breaks at the round top having
NEVER evaluated the force-plan gate. No fixed margin can fix this — batch size is
unbounded.

`should_defer_budget_break` closes it structurally: at the break edge, an
unsubmitted planning pass with submit_plan wired defers the break exactly ONCE,
and the deferred round then satisfies `budget_near` trivially so the EXISTING
force-plan gate pins submit_plan. These pin (1) the leak the margin misses, (2)
that the defer + the existing gate compose to close it, (3) the one-shot guard,
(4) that every other case is untouched.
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


def _defer(**kw):
    base = dict(
        task_type="planning", submit_tool_called=False,
        tool_names=_TOOLS, already_deferred=False,
    )
    base.update(kw)
    return _ffp.should_defer_budget_break(**base)


def _force(**kw):
    base = dict(
        task_type="planning", submit_tool_called=False,
        round_idx=5, max_rounds=14, tool_names=_TOOLS,
    )
    base.update(kw)
    return _ffp.should_force_submit_plan(**base)


# ── The leak: a batch bigger than the fixed margin ─────────────────────────
def test_margin_misses_a_batch_bigger_than_the_margin():
    # margin is 8, max_tool_calls 80 → force window is [72, 80). The pass sits at
    # 71 (headroom), then one parallel read batch of 13 lands: 71 -> 84. The
    # force gate was never true at 71 (71 < 72) and the loop now breaks at the
    # round top (84 >= 80) BEFORE the gate runs again. This is the leak.
    assert _force(total_tool_calls=71, max_tool_calls=80) is False  # never fired


def test_defer_fires_at_that_break_edge():
    # At the break edge (84 >= 80), the defer gate rescues the unsubmitted
    # planning pass instead of returning empty output.
    assert _defer() is True


def test_deferred_round_then_forces_submit_plan():
    # After the deferred round runs, total is past the cap so budget_near is
    # trivially satisfied and the EXISTING force-plan gate pins submit_plan.
    assert _force(total_tool_calls=84, max_tool_calls=80) is True


# ── One-shot: never loop ───────────────────────────────────────────────────
def test_one_shot_guard_never_defers_twice():
    assert _defer(already_deferred=True) is False


def test_never_once_a_plan_was_submitted():
    assert _defer(submit_tool_called=True) is False


# ── Blast radius: every other case untouched ───────────────────────────────
def test_never_for_non_planning_stage():
    for stage in ("analysis", "spec_gen", "discovery", "execution", ""):
        assert _defer(task_type=stage) is False, stage


def test_never_when_submit_plan_not_wired():
    assert _defer(tool_names=["read_file", "search_codebase"]) is False
    assert _defer(tool_names=[]) is False
    assert _defer(tool_names=None) is False
