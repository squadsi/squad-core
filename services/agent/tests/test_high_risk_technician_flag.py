"""Risk-tiered autonomy, Increment 2 (async half): a HIGH/CRITICAL change
opened by a NON-TECHNICAL user posts a non-blocking heads-up so a technician
reviews at the PR. Never blocks/strands the spec (LEGIBLE_APPROVAL_TIERED_
AUTONOMY_PLAN 2026-08-17).
"""
import asyncio
from types import SimpleNamespace
from unittest import mock

from v2.orchestration import spec_orchestrator as so


def _todos(risk="medium"):
    return [{"id": "t1", "description": "do a thing",
             "data": {"title": "Do a thing", "risk": risk}}]


_SPEC = {"id": "spec_1", "user_message": "x", "analysis": {"intent": "x"}}


def _run_flag(*, risk, nontech, wa=None, spec=None):
    wa = wa or mock.AsyncMock()
    fake_self = SimpleNamespace(wa_send=wa)
    with mock.patch.object(so, "_opener_is_nontechnical", return_value=nontech):
        asyncio.run(so.SpecOrchestrator._flag_high_risk_for_technician(
            fake_self, spec or _SPEC, _todos(risk),
            "phone1", "tenant1", "slack", "chan1"))
    return wa


def test_high_risk_nontechnical_flags_technician():
    wa = _run_flag(risk="high", nontech=True)
    assert wa.await_count == 1
    _, args, _ = wa.mock_calls[0]
    note = args[1]
    assert "higher-risk" in note and "technician" in note and "pull request" in note


def test_critical_risk_also_flags():
    wa = _run_flag(risk="critical", nontech=True)
    assert wa.await_count == 1


def test_low_risk_does_not_flag():
    wa = _run_flag(risk="medium", nontech=True)
    assert wa.await_count == 0


def test_technical_opener_does_not_flag():
    # even a high-risk change: a technical opener judged the plan themselves
    wa = _run_flag(risk="high", nontech=False)
    assert wa.await_count == 0


def test_never_raises_when_send_fails():
    boom = mock.AsyncMock(side_effect=RuntimeError("channel down"))
    # must swallow — a heads-up failure can NEVER break execution
    wa = _run_flag(risk="high", nontech=True, wa=boom)
    assert wa.await_count == 1  # attempted, error swallowed, no raise
