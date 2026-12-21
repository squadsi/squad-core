"""Regression for alex spec_1ea0674fdbb94e81 (Aya's certificate bug), 2026-09-29.

`_recover_stuck_specs` reaped a spec that was PARKED on a planner clarification
as "stuck past deadline". `planner_park.park_session` flips the SESSION to
`SPEC_AWAITING_PLANNER_ANSWER` and marks the milestone `awaiting_user_input`,
but the SPEC row stays `'executing'` — and this sweep reads `specs.state`, so
after STUCK_SPEC_MINUTES of the EXPECTED human-wait silence it killed all three
Backend-v1 todos + the spec while the todo-2/3 clarification sat unanswered.

Fix: the sweep excludes specs whose session is in a human/operator wait state
(`planner_park.HALT_STATES`). These source-level pins keep the exemption from
being silently dropped; the HALT_STATES contract test keeps it aligned with the
park that produces the state. No DB needed (mirrors test_stuck_spec_child_activity).
"""
from __future__ import annotations

from pathlib import Path


def _sweep_body() -> str:
    src = (Path(__file__).parent.parent / "v2" / "recovery_agent.py").read_text()
    i = src.find("async def _recover_stuck_specs(")
    assert i > 0, "could not locate _recover_stuck_specs"
    return src[i:i + 4500]


def test_sweep_exempts_human_wait_sessions():
    body = _sweep_body()
    assert "NOT EXISTS" in body and "v2_sessions" in body, (
        "stuck-spec sweep must exclude specs whose session is parked on a human "
        "(NOT EXISTS against v2_sessions) — else a planner-clarification wait is "
        "reaped as 'stuck past deadline'"
    )
    assert "vs.id = s.session_id" in body, (
        "the exemption must join the spec's OWN session (vs.id = s.session_id)"
    )


def test_sweep_uses_planner_park_halt_states():
    assert "HALT_STATES" in _sweep_body(), (
        "the exempted states must come from planner_park.HALT_STATES (single "
        "source of truth), not a divergent hardcoded copy"
    )


def test_halt_states_cover_planner_answer_wait():
    """Contract: the states the sweep exempts MUST include the planner-park
    wait (and the approval gate) — otherwise the fix wouldn't cover the incident
    it was built for. If HALT_STATES changes, this test makes it loud."""
    from v2.orchestration.planner_park import HALT_STATES
    from v2.states import SPEC_AWAITING_PLANNER_ANSWER

    assert SPEC_AWAITING_PLANNER_ANSWER in HALT_STATES
    assert "awaiting_approval" in HALT_STATES
    assert "paused" in HALT_STATES
