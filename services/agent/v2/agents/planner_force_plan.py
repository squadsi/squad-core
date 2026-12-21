"""planner_force_plan — force the planner to COMMIT a plan on its final round.

The #1 residual cause of a customer spec that "doesn't execute" despite a
correct request (live 2026-09-14: spec_0679d9 certificate-button milestone and a
cluster of Example partials): a PLANNING pass where the model (Sonnet-5) loops
reading source for its WHOLE round budget and NEVER calls ``submit_plan``. The
engine's round loop then returns empty, the planner-chain's ``gate_empty`` walks
to the next model which does the SAME, and after ~3 model hops (spec_0679d9: 41
planning rounds / 54 calls) the milestone drops to ``partial_success`` with
"Analysis produced no output" — the read work wasted, ZERO code executed.

Why the existing nets miss it: the 45%/80% pressure nudges *ask* the model to
call submit_plan, but a reasoning model can ignore prose and keep tool-looping;
``_force_answer`` DISABLES tools and asks for prose, which for a planning task is
not a usable plan; and read-first recovery only fires on a CONCLUSION/BLOCK, not
on silent emptiness.

The fix: on the LAST round of a planning pass, if ``submit_plan`` is wired and
still hasn't fired, force ``tool_choice`` to it — the model MUST emit the plan,
and the loop's existing submit-capture turns the args into the machine plan. The
planner prompt already routes a genuine blocker to a ``BLOCKED:`` line INSIDE
submit_plan, so a real blocker still surfaces as a recoverable block — the pass
just can never return silent emptiness again. One round, planning-only,
unsubmitted-only → tiny blast radius.

Pure w.r.t. its arguments so the decision is unit-testable in isolation.
"""
from __future__ import annotations

from typing import Iterable

# OpenAI-format tool_choice that pins the next completion to submit_plan.
# litellm normalises this to each provider's native format (Anthropic tool_choice
# {"type":"tool","name":...}, etc.).
SUBMIT_PLAN_TOOL_CHOICE = {"type": "function", "function": {"name": "submit_plan"}}

# The stage(s) whose output IS a submit_plan. Only these are forced (analysis /
# spec_gen / discovery conclude differently and must stay free-form).
_PLAN_STAGES = frozenset({"planning"})

# Headroom before the TOOL-CALL budget so the force fires on a round the loop
# will still RUN. The engine breaks at the TOP of a round once total_tool_calls
# >= max_tool_calls, so a calls-bound spinner (parallel read batches) can exhaust
# the budget and exit BEFORE the last round is ever reached (fable 2026-09-14).
# The margin covers one more parallel read batch + the single forced submit call.
_TOOL_BUDGET_MARGIN = 8


def should_force_submit_plan(
    *,
    task_type: str,
    submit_tool_called: bool,
    round_idx: int,
    max_rounds: int,
    tool_names: Iterable[str],
    total_tool_calls: int = 0,
    max_tool_calls: int = 0,
) -> bool:
    """True when THIS round should pin ``tool_choice`` to submit_plan.

    Fires only for a PLANNING pass that has NOT submitted a plan and has the
    ``submit_plan`` tool wired, on EITHER terminal edge of its budget:
      • the LAST ROUND (``round_idx >= max_rounds - 1``), or
      • the TOOL BUDGET about to break (``total_tool_calls >= max_tool_calls -
        margin``) — the calls-bound spinner that would otherwise exit at the
        round-top budget break before the last round.
    Every other case returns False so a healthy planner that submits on its own —
    and every non-planning stage — is completely untouched. Pure; never raises."""
    if task_type not in _PLAN_STAGES:
        return False
    if submit_tool_called:
        return False
    if "submit_plan" not in set(tool_names or ()):
        return False
    last_round = bool(max_rounds and max_rounds > 0 and round_idx >= max_rounds - 1)
    budget_near = bool(
        max_tool_calls and max_tool_calls > 0
        and total_tool_calls >= max_tool_calls - _TOOL_BUDGET_MARGIN
    )
    return last_round or budget_near


def should_defer_budget_break(
    *,
    task_type: str,
    submit_tool_called: bool,
    tool_names: Iterable[str],
    already_deferred: bool,
) -> bool:
    """True when the engine's TOOL-BUDGET-exhaustion break must be DEFERRED for
    exactly ONE more round, so the final forced submit_plan round can run.

    The residual leak `should_force_submit_plan`'s ``budget_near`` margin cannot
    close: the round loop breaks at the ROUND TOP the instant
    ``total_tool_calls >= max_tool_calls`` (unified.py), which is BEFORE the
    force-plan gate is evaluated in the round body. ``budget_near`` only fires
    on a round the loop actually RUNS, and it uses a FIXED margin
    (``_TOOL_BUDGET_MARGIN``). A single parallel read batch LARGER than that
    margin jumps ``total_tool_calls`` from below the window straight past the
    cap, so the loop breaks at the round top having NEVER pinned submit_plan →
    the planning pass returns "Analysis produced no output" with ZERO code
    executed (the #1 residual "doesn't execute" class this module exists to
    close). No fixed margin can fix this — the batch size is unbounded.

    So on that break edge, for a PLANNING pass that has NOT submitted a plan and
    HAS ``submit_plan`` wired, defer the break exactly ONCE (the
    ``already_deferred`` one-shot guard prevents any loop): the deferred round
    then satisfies ``budget_near`` trivially (``total >= max > max - margin``),
    so the EXISTING force-plan gate pins ``tool_choice`` to submit_plan and the
    round's own capture / billing / stall-guard / error handling are all reused
    unchanged. A genuine blocker still surfaces via the ``BLOCKED:`` escape hatch
    INSIDE submit_plan. Planning-only, unsubmitted-only, wired-only, one-shot →
    tiny blast radius. Pure; never raises."""
    if already_deferred:
        return False
    if task_type not in _PLAN_STAGES:
        return False
    if submit_tool_called:
        return False
    if "submit_plan" not in set(tool_names or ()):
        return False
    return True


__all__ = [
    "should_force_submit_plan",
    "should_defer_budget_break",
    "SUBMIT_PLAN_TOOL_CHOICE",
]
