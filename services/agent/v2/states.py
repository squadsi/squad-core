"""v2/states.py — the SINGLE source of state truth (CODE_EXCELLENCE_PLAN P0.2).

The 2026-07-02 audit found six drifted terminal-state lists (some already
stale the same night they were checked — two admin modules were missing
`no_changes_needed` within hours of its birth). Every consumer imports a
PURPOSE-NAMED set from here; the state-source ratchet
(tests/test_code_ratchets.py) blocks new local lists.

Rule: sets here are named for their PURPOSE, not just their table —
"terminal" legitimately differs per consumer (the sibling-reap trigger
deliberately excludes `completed`; the /status active filter doesn't).
Never merge two purposes into one set to save a line.

Mirrors migration 026 + 067 CHECK constraints — update BOTH together.
"""
from __future__ import annotations

# ── SPEC states (specs.state — migrations 026 + 067 + 079) ───────────────

SPEC_STATES: frozenset[str] = frozenset({
    "generating", "generation_failed",
    "pending_approval", "approved", "revising",
    "rejected", "executing",
    "completed", "partial_success", "failed",
    "cancelled", "expired", "no_changes_needed",
    # Honest terminal for a bug fix the REPRODUCE+VERIFY gate applied but
    # could NOT prove resolves the diagnosed failure (reproduce-verify
    # =apply). Migration 079 relaxes specs_state_valid to allow it — never
    # write it before that constraint is relaxed or the spec write is rejected.
    "completed_unverified",
})

# Every state a spec can END in — the filter for "is this spec active?"
# (/status, admin lists, supervision availability, billing quota scans).
SPEC_TERMINAL: frozenset[str] = frozenset({
    "completed", "partial_success", "failed",
    "cancelled", "expired", "rejected", "generation_failed",
    "no_changes_needed", "completed_unverified",
})

# The sibling-milestone REAP trigger for update_spec's IMMEDIATE chokepoint.
# EXCLUDES `completed`/`completed_unverified` ON PURPOSE — but NOT because
# "nothing is left to reap" (a sibling CAN be stuck `executing` when a spec
# finalizes successfully, e.g. a deploy restart mid-flight — spec_7bea372df8,
# 2026-08-16). The reason is that this chokepoint fires the INSTANT the state
# flips, with NO staleness guard, so reaping here would kill a slow-but-LIVE
# parallel sibling. The stuck case under a successful spec is caught instead by
# `recovery_agent._sweep_failed_spec_orphan_claims`, which has a 10-min
# staleness guard and marks a PR'd milestone `complete` (shipped), not `failed`.
SPEC_SIBLING_REAP: frozenset[str] = frozenset({
    "failed", "partial_success", "cancelled", "expired", "rejected",
})

SPEC_ACTIVE: frozenset[str] = SPEC_STATES - SPEC_TERMINAL

# ── TODO states (todos.status — migration 026) ───────────────────────────

TODO_STATES: frozenset[str] = frozenset({
    "pending", "executing", "completed",
    "failed", "cancelled", "skipped",
})

# ── MILESTONE terminal (milestones.status) ───────────────────────────────

# NOTE milestone vocabulary uses "complete" (no d) — historical.
MILESTONE_TERMINAL: frozenset[str] = frozenset({
    "complete", "cancelled", "skipped", "failed",
})

# ── SESSION states (v2_sessions.state) ───────────────────────────────────

# Sessions have a large open vocabulary (interactive/parked states are
# defined by their flows); the CANONICAL parts are the terminal set and
# the background-processing set the recovery machinery keys on.
SESSION_TERMINAL: frozenset[str] = frozenset({
    "completed", "expired", "failed", "cancelled",
})

SESSION_BACKGROUND: frozenset[str] = frozenset({
    "analyzing", "executing", "planning",
})

# Parked-on-customer session state for the v2 per-todo pipeline: the planner
# asked its OWN clarifying question (ASK_USER) and the todo waits for the
# answer. NOT a work state (replies must route, not bounce as "busy") and NOT an
# auto-approvable gate (nobody may synthesize a customer's answer). Owner:
# v2/orchestration/planner_park.py (2026-09-05, spec_89e4290 / spec_66215abe).
SPEC_AWAITING_PLANNER_ANSWER = "spec_awaiting_planner_answer"


def is_awaiting_human(state) -> bool:
    """2026-11-02 (owner 17:35): a session parked on a PERSON (planner answer, clarification,
    approval / confirmation, user input, preview) runs nothing — idle for deploy gates.
    awaiting_ci is a machine wait, not a human one."""
    s = str(state or "")
    return s != "awaiting_ci" and ("awaiting" in s or s.endswith(("pending_approval",
                                                                  "pending_confirmation")))


# 2026-11-08: the session
# states that wait on a PERSON without "awaiting" in their name — e.g. 59cd4869 sat in
# waiting_for_continue_or_new from 13:49 and held every deploy for 1 h 30. Running jobs,
# leases and the work states still block. off = only is_awaiting_human (as before).
HUMAN_WAIT_STATES = frozenset({"waiting_for_continue_or_new", "waiting_for_project_choice",
                               "waiting_for_clarification"})


def gate_ignores_awaiting_human() -> bool:
    return True


def idle_for_gate(state) -> bool:
    """True when a session in this state never blocks a deploy / idle gate."""
    if is_awaiting_human(state):
        return True
    return gate_ignores_awaiting_human() and str(state or "") in HUMAN_WAIT_STATES


__all__ = [
    "HUMAN_WAIT_STATES", "gate_ignores_awaiting_human", "idle_for_gate",
    "SPEC_STATES", "SPEC_TERMINAL", "SPEC_SIBLING_REAP", "SPEC_ACTIVE",
    "TODO_STATES", "MILESTONE_TERMINAL",
    "SESSION_TERMINAL", "SESSION_BACKGROUND", "SPEC_AWAITING_PLANNER_ANSWER",
    "is_awaiting_human",
]
