"""2026-10-13 — conversation-level clarification budget.

The per-session round cap bounds ONE clarification session, but NOT a user who
gets re-clarified across SEQUENTIAL sessions: each fresh message opens a new
clar_ session (supersede rule) asking 2-3 MORE questions, with no memory of how
many were already answered. One non-technical Example user got 11 questions /
5 sessions / 39 min. These tests pin the cumulative budget (gate proceeds
best-effort once the budget is hit) + the prompt rule that forbids asking a
non-technical user to make technical/code choices.
"""
from __future__ import annotations

import asyncio

from clarification import gate


def _run(coro):
    return asyncio.run(coro)


class _CR:
    def __init__(self, score, missing=None):
        self.score = score
        self.missing = missing or []


def _setup(monkeypatch, *, count, budget=4, score=0.2):
    monkeypatch.setattr(gate, "is_enabled", lambda t: True)
    monkeypatch.setattr(gate, "_threshold", lambda t: 0.55)
    monkeypatch.setattr(gate, "_conversation_budget", lambda t: budget)
    monkeypatch.setattr(gate, "_budget_window_min", lambda t: 120)
    monkeypatch.setattr(gate, "score_confidence", lambda text: _CR(score))
    monkeypatch.setattr(
        gate.state, "recent_question_count",
        lambda phone, tenant_id, within_minutes: count)


def test_budget_exhausted_proceeds_without_asking(monkeypatch):
    _setup(monkeypatch, count=5, budget=4)

    async def _boom(**kw):
        raise AssertionError("must NOT generate questions once budget is hit")
    monkeypatch.setattr(gate, "generate_questions", _boom)

    d = _run(gate.evaluate_fresh_message(
        text="رسالة غامضة", tenant_id="t", phone="p",
        workspace_id="w", channel="wa", chat_id="c"))
    assert isinstance(d, gate.Proceed)
    assert d.rounds_used == 0


def test_under_budget_still_asks(monkeypatch):
    _setup(monkeypatch, count=0, budget=4)

    async def _qs(**kw):
        return ["ما الصفحة المعنية؟"]
    monkeypatch.setattr(gate, "generate_questions", _qs)
    monkeypatch.setattr(gate.state, "open_clarification", lambda **kw: "clar_test")

    d = _run(gate.evaluate_fresh_message(
        text="خليه أحسن", tenant_id="t", phone="p",
        workspace_id="w", channel="wa", chat_id="c"))
    assert isinstance(d, gate.Ask)
    assert d.session_id == "clar_test"


def test_recent_question_count_fails_open_on_db_error(monkeypatch):
    # The real fail-open: a DB error inside recent_question_count must return 0
    # (→ never suppress a legitimate first clarification), not raise.
    from clarification import state

    class _Boom:
        def __enter__(self):
            raise RuntimeError("db down")

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(state.db, "get_cursor", lambda: _Boom())
    assert state.recent_question_count("p", "t", 120) == 0


def test_prompt_forbids_technical_choices_and_targets_non_technical():
    from clarification import questions
    s = questions._SYSTEM
    assert "NON-TECHNICAL" in s
    # forbids asking the user to pick code locations / backends / endpoints
    assert "repositories, projects" in s and "endpoints" in s
    # tells the model to resolve code-answerable things itself
    assert "determine from the codebase" in s
    assert "NOT a question for the user" in s


def test_grounded_emit_path_has_the_budget_guard():
    # The prod path is discovery's _emit_grounded_clarification (not the cold
    # gate). fable's R1: the budget check MUST be wired there too, else the
    # flood recurs with SQ_DISCOVERY_ENABLED=true. Source-level assertion
    # (the orchestrator can't be imported under py3.9 locally).
    import os
    p = os.path.join(os.path.dirname(__file__), "..", "v2", "orchestration",
                     "spec_orchestrator.py")
    src = open(p, encoding="utf-8").read()
    emit = src.split("_emit_grounded_clarification")[-1][:4000]
    assert "recent_question_count" in emit
    assert "_conversation_budget" in emit


def test_discovery_prompt_bans_technical_questions():
    # Part 2 on the REAL path: discovery's own grounded questions are governed
    # by INTENT_FIDELITY_GUIDANCE, which must forbid technical/code-choice asks.
    # Source-level assertion (v2/__init__ can't import under py3.9 locally).
    import os
    p = os.path.join(os.path.dirname(__file__), "..", "v2", "agents",
                     "discovery", "prompt_builder.py")
    g = open(p, encoding="utf-8").read()
    assert "NON-TECHNICAL" in g
    assert "repositories, backends" in g
    assert "FEWEST questions" in g
