"""
tests/test_v2_brain_live.py — Live LLM integration tier for brain/classify.

This file is the "integration test tier" requested on 2026-04-15 as a
companion to the unit-only tests/test_v2_brain.py. It exercises the
real GLM API through v2.brain.decide() and v2.brain.classify(),
asserting that production-shaped inputs survive the full round trip:

    user message → _build_user_prompt → _llm_structured_call →
    litellm.completion → parse → validate → BrainDecision

All tests in this file are marked @pytest.mark.live and self-skip
when GLM_API_KEY is unset, so they do NOT run during `pytest`
without opt-in. To execute:

    export GLM_API_KEY=sk-...
    pytest -m live services/agent/tests/test_v2_brain_live.py

Budget: one full run is ~15 brain calls × ~$0.001/call = ~$0.015
per full invocation, well inside the "cheap daily smoke test" band.

Each real-call test logs to `llm_decisions` exactly like production,
so after a run you can inspect quality in the admin dashboard or via:

    SELECT task_type, model, confidence, LEFT(response_raw, 100)
      FROM llm_decisions
     WHERE session_id LIKE 'brain_live_test_%'
     ORDER BY created_at DESC;
"""
from __future__ import annotations

import os
import time
import uuid

import pytest

from v2 import brain

# Every test in this module is live — mark at module level.
pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        not os.getenv("GLM_API_KEY"),
        reason="GLM_API_KEY not set — live LLM tests skipped",
    ),
]


# ═════════════════════════════════════════════════════════════════════
# brain.decide() — production-shaped intent + routing verdicts
# ═════════════════════════════════════════════════════════════════════
#
# Each case is a real production pattern we've seen drift on in the
# past. The assertions are loose on exact wording (LLMs drift) but
# strict on the load-bearing structured fields: intent, project_ids,
# next_action, confidence.

_FAKE_PROJECTS = [
    {"id": "proj_backend",  "name": "b2b-backend",  "description": "FastAPI API for learners + enrollments"},
    {"id": "proj_panel",    "name": "admin-panel",  "description": "Next.js admin dashboard"},
    {"id": "proj_web",      "name": "marketing",    "description": "Public marketing site"},
]


def _sid() -> str:
    """Unique session id so test rows are easy to find in llm_decisions."""
    return f"brain_live_test_{uuid.uuid4().hex[:12]}"


class TestBrainDecideLive:
    def test_backend_bug_routes_to_backend_project(self):
        """A backend-flavored bug report should pick proj_backend with high confidence."""
        decision = brain.decide(
            message=(
                "learners endpoint is broken — /api/learners returns 500 when "
                "the user isn't in MAS_B2B_ASI_Users. stack trace shows a KeyError"
            ),
            active_session=None,
            history=[],
            projects=_FAKE_PROJECTS,
            user_role="developer",
            session_id=_sid(),
            phone="+999000001",
            tenant_id="live_test",
        )
        assert decision.intent in ("new_task", "feedback"), f"got intent={decision.intent}"
        assert "proj_backend" in decision.project_ids, (
            f"expected proj_backend, got {decision.project_ids}"
        )
        assert decision.confidence >= 0.6, f"confidence too low: {decision.confidence}"
        # Should never be "unclear" on a clear backend bug report.
        assert decision.intent != "unclear"

    def test_ui_bug_routes_to_admin_panel(self):
        decision = brain.decide(
            message="the admin panel sidebar menu is cut off on mobile Safari",
            projects=_FAKE_PROJECTS,
            session_id=_sid(),
            phone="+999000002",
            tenant_id="live_test",
        )
        assert decision.intent in ("new_task", "feedback")
        assert "proj_panel" in decision.project_ids
        assert decision.confidence >= 0.5

    def test_cross_project_request_returns_multiple_project_ids(self):
        """A feature spanning backend + admin panel + web should surface multiple projects."""
        decision = brain.decide(
            message=(
                "add a user-move feature — backend API to move learners between "
                "tenants, admin panel UI to trigger it, and a marketing page "
                "explaining the feature"
            ),
            projects=_FAKE_PROJECTS,
            session_id=_sid(),
            phone="+999000003",
            tenant_id="live_test",
        )
        assert decision.intent == "new_task"
        # At LEAST backend + panel; web is nice-to-have. Don't over-constrain.
        assert "proj_backend" in decision.project_ids
        assert "proj_panel" in decision.project_ids
        assert len(decision.project_ids) >= 2

    def test_greeting_is_chat_not_task(self):
        """Pure greeting must NOT be classified as a new_task."""
        decision = brain.decide(
            message="hi, how are you?",
            projects=_FAKE_PROJECTS,
            session_id=_sid(),
            phone="+999000004",
            tenant_id="live_test",
        )
        assert decision.intent in ("chat", "unclear"), (
            f"greeting got classified as {decision.intent}"
        )
        # next_action for a greeting should be 'reply', not 'create_task' or 'execute'.
        assert decision.next_action == "reply"

    def test_followup_on_active_session_detected(self):
        """With an active session in context, a short 'yes proceed' should read as approval."""
        decision = brain.decide(
            message="yes go ahead",
            active_session={
                "id": "sess_test_123",
                "state": "pending_analysis_approval",
                "project_ids": ["proj_backend"],
                "last_activity_minutes_ago": 2,
            },
            projects=_FAKE_PROJECTS,
            session_id=_sid(),
            phone="+999000005",
            tenant_id="live_test",
        )
        # Should land on approve-ish intent with continuation of the session.
        assert decision.intent in ("approve", "feedback")
        assert decision.continues_session in ("sess_test_123", "")


# ═════════════════════════════════════════════════════════════════════
# brain.classify() — GATE 1 / GATE 2 shape
# ═════════════════════════════════════════════════════════════════════


_GATE1_SYSTEM_PROMPT = (
    "You are a strict validator. You receive an analysis text and must "
    "decide if it is a real analysis (investigates the problem, names "
    "files or functions, identifies a root cause) or a refusal/stub "
    "(apology, 'I cannot', empty). Return strict JSON: "
    '{"valid": true|false, "reason": "...", "confidence": 0.0..1.0}'
)

_REAL_ANALYSIS_SAMPLE = """
The /api/learners endpoint fails with KeyError because
services/api/routes/learners.py:142 assumes user.metadata['b2b_group']
always exists. For users not in MAS_B2B_ASI_Users, that key is absent,
and the bare `user.metadata['b2b_group']` access raises instead of
returning None. Fix: use .get('b2b_group') with an explicit default.
""".strip()

_REFUSAL_SAMPLE = (
    "I'm sorry, I cannot complete this request. Please provide more "
    "information about what you need."
)


class TestBrainClassifyLive:
    def test_classify_accepts_real_analysis(self):
        result = brain.classify(
            system_prompt=_GATE1_SYSTEM_PROMPT,
            user_prompt=f"Analysis to validate:\n{_REAL_ANALYSIS_SAMPLE}",
            kind="gate1_analysis_live",
            task_type="validation",
            session_id=_sid(),
            phone="+999000010",
            tenant_id="live_test",
        )
        assert result, "classify returned empty dict — total failure"
        assert result.get("valid") is True, (
            f"real analysis was rejected: reason={result.get('reason')}"
        )
        assert float(result.get("confidence", 0)) >= 0.5

    def test_classify_rejects_refusal_stub(self):
        result = brain.classify(
            system_prompt=_GATE1_SYSTEM_PROMPT,
            user_prompt=f"Analysis to validate:\n{_REFUSAL_SAMPLE}",
            kind="gate1_analysis_live",
            task_type="validation",
            session_id=_sid(),
            phone="+999000011",
            tenant_id="live_test",
        )
        assert result, "classify returned empty dict — total failure"
        assert result.get("valid") is False, (
            "refusal stub passed as valid analysis — GATE 1 is broken"
        )


# ═════════════════════════════════════════════════════════════════════
# Latency budget guard — cheap smoke to catch regressions
# ═════════════════════════════════════════════════════════════════════
#
# These assertions are INTENTIONALLY loose. The point is to catch a
# 10x regression (20s → 200s), not to enforce a specific SLO. If the
# GLM account is rate-throttled or the model chain is mis-ordered,
# these blow the budget and fail loudly.


class TestBrainLatencyBudget:
    BUDGET_SECONDS = 60.0  # 2x the new brain-timeout default

    def test_decide_completes_under_budget(self):
        t0 = time.perf_counter()
        decision = brain.decide(
            message="add retry logic to the webhook handler",
            projects=_FAKE_PROJECTS,
            session_id=_sid(),
            phone="+999000020",
            tenant_id="live_test",
        )
        elapsed = time.perf_counter() - t0
        assert elapsed < self.BUDGET_SECONDS, (
            f"brain.decide() took {elapsed:.1f}s — exceeds {self.BUDGET_SECONDS}s budget"
        )
        # If we timed out into a failure shape, surface that too.
        assert decision.intent != "unclear" or decision.reasoning == "", (
            f"decide returned failure shape: {decision.reasoning}"
        )

    def test_classify_completes_under_budget(self):
        t0 = time.perf_counter()
        result = brain.classify(
            system_prompt=_GATE1_SYSTEM_PROMPT,
            user_prompt=f"Analysis to validate:\n{_REAL_ANALYSIS_SAMPLE}",
            kind="latency_probe",
            task_type="validation",
            session_id=_sid(),
            phone="+999000021",
            tenant_id="live_test",
        )
        elapsed = time.perf_counter() - t0
        assert elapsed < self.BUDGET_SECONDS, (
            f"brain.classify() took {elapsed:.1f}s — exceeds {self.BUDGET_SECONDS}s budget"
        )
        assert result, "classify returned empty dict (total failure) under budget check"
