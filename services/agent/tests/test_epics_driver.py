"""test_epics_driver — the headless driver's gate policy (fable-corrected).

The load-bearing invariants from the fable re-review:
  • spec_pending_approval is the ONLY state that yields 'approve'.
  • the preview / confirmation / batch gates NEVER yield 'approve' (approving there
    re-executes the whole spec — dup PRs/cost). They surface as 'park_ping'.
  • every other human gate parks + pings; terminal → done; in-flight → wait.
"""
from v2.epics.driver import (
    HUMAN_PARK_STATES,
    NEVER_APPROVE_GATES,
    driver_action,
    epic_phone,
    is_epic_phone,
    parse_epic_phone,
)


def test_only_spec_pending_approval_is_approved():
    assert driver_action("spec_pending_approval") == "approve"


def test_preview_gate_is_never_approved():
    # THE landmine: approving at preview re-executes the spec from todo 0.
    assert driver_action("spec_awaiting_preview_approval") == "park_ping"
    assert driver_action("spec_awaiting_preview_approval") != "approve"


def test_no_never_approve_gate_yields_approve():
    for g in NEVER_APPROVE_GATES:
        assert driver_action(g) != "approve", g
        assert driver_action(g) == "park_ping", g


def test_human_gates_park_and_ping():
    for g in HUMAN_PARK_STATES:
        assert driver_action(g) == "park_ping", g


def test_confirmation_windows_wait_not_block():
    # the ~7s post-approve confirmation window is transient/self-resolving — must
    # be 'wait', not 'park_ping' (else ~12-25% of specs false-block; fable fix).
    for g in ("spec_pending_confirmation", "spec_todos_pending_confirmation",
              "spec_plans_pending_confirmation"):
        assert driver_action(g) == "wait", g


def test_terminal_spec_is_done_regardless_of_session():
    for term in ("completed", "partial_success", "failed", "completed_unverified",
                 "no_changes_needed", "cancelled"):
        # even if the session still shows an approval gate, terminal wins
        assert driver_action("spec_pending_approval", spec_state=term) == "done"


def test_in_flight_waits():
    assert driver_action("executing") == "wait"
    assert driver_action("spec_generating") == "wait"


def test_unknown_state_waits_never_approves():
    assert driver_action("some_new_state") == "wait"
    assert driver_action("") == "wait"


def test_epic_phone_roundtrip():
    p = epic_phone(7, 42)
    assert p == "epic:7:42"
    assert parse_epic_phone(p) == (7, 42)
    assert is_epic_phone(p) is True
    assert parse_epic_phone("+905348707240") is None
    assert is_epic_phone("whatsapp-user") is False
