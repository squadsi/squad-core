"""Recovery-resumed retries must climb the model ladder (A2, 2026-07-13).

The per-todo auto-retry driver bumps auto_retry_count[idx] before re-kickoff
(the kickoff derives the model rung from it). But when the container died
BETWEEN the recorded failed attempt and that bump (the recovery sweep's
"orphan-mid-retry" class), the counter still held the OLD attempt number —
so recovery re-ran the todo on the SAME rung-0 model that just failed,
violating "never re-dispatch the same model with the same input".

`bump_rung_for_resume` completes the interrupted scheduling step.
"""
from __future__ import annotations

from v2.orchestration import retry_ladder


def _patch_state(monkeypatch, initial: dict):
    """Route the ladder's read/persist through an in-memory dict."""
    state = {"v2": dict(initial), "persisted": []}

    monkeypatch.setattr(
        "v2.orchestration.spec_pipeline_v2._v2_data_from_session",
        lambda session: dict(state["v2"]))

    def _persist(sid, v2, session=None):
        state["v2"] = dict(v2)
        state["persisted"].append(sid)

    monkeypatch.setattr(
        "v2.orchestration.spec_pipeline_v2._v2_persist", _persist)
    return state


def test_resume_bumps_to_next_rung(monkeypatch):
    """Failed attempt 1 recorded, driver died before bumping → resume must
    run as attempt 2 (rung 1), not attempt 1 (rung 0)."""
    state = _patch_state(monkeypatch, {"auto_retry_count": {"3": 1}})
    got = retry_ladder.bump_rung_for_resume({"id": "sid_x"}, 3, 1)
    assert got == 2
    assert state["v2"]["auto_retry_count"]["3"] == 2
    assert state["persisted"] == ["sid_x"]


def test_never_bumps_downward(monkeypatch):
    """If the driver DID bump before dying (counter already ahead), resume
    keeps the higher value — no double-bump, no downgrade."""
    state = _patch_state(monkeypatch, {"auto_retry_count": {"3": 3}})
    got = retry_ladder.bump_rung_for_resume({"id": "sid_x"}, 3, 1)
    assert got == 3
    assert state["v2"]["auto_retry_count"]["3"] == 3
    assert state["persisted"] == []  # no-op → no write


def test_missing_counter_defaults_to_attempt_2(monkeypatch):
    state = _patch_state(monkeypatch, {})
    got = retry_ladder.bump_rung_for_resume({"id": "s"}, 0, 1)
    assert got == 2
    assert state["v2"]["auto_retry_count"]["0"] == 2


def test_failure_is_safe_and_returns_old_attempt(monkeypatch):
    """A broken persist must never sink the recovery sweep — the resume just
    proceeds on the old rung (pre-fix behavior)."""
    monkeypatch.setattr(
        "v2.orchestration.spec_pipeline_v2._v2_data_from_session",
        lambda session: (_ for _ in ()).throw(RuntimeError("boom")))
    got = retry_ladder.bump_rung_for_resume({"id": "s"}, 1, 2)
    assert got == 2  # falls back to last_attempt_no, no raise


def test_recovery_sweep_calls_the_ladder():
    """Source pin: the orphan-mid-retry re-kickoff must bump the rung first."""
    import inspect

    from v2 import recovery_agent
    src = inspect.getsource(recovery_agent)
    assert "bump_rung_for_resume" in src, (
        "the recovery sweep must complete the interrupted scheduling step "
        "before re-kickoff — otherwise the resume repeats the failed rung-0 "
        "model with the same input."
    )
