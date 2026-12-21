"""Tests for the revise guard (2026-07-22 incident).

Pins: a placeholder todo can NEVER pass (the incident's exact shape), an
empty regen never passes, silent hollowing is rejected while explicit
narrowing passes, the draft context is bounded and names projects, the
rejection message keeps the old plan and lists the project catalog, and the
orchestrator wires both halves at the revise seam.

Runnable:
  - pytest services/agent/tests/test_revise_guard.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from v2.orchestration import revise_guard as rg  # noqa: E402


def _todo(desc, state="", pids=None):
    return {"description": desc, "state": state,
            "edit_project_ids": pids or []}


_EIGHT = [_todo(f"Implement real SCORM work item number {i} in detail")
          for i in range(8)]


# ── evaluate ─────────────────────────────────────────────────────────────


def test_the_incident_shape_is_always_rejected():
    """8 todos → one 'Placeholder — awaiting clarification'. Reduction intent
    in the feedback must NOT save it — a placeholder never ships."""
    new = [_todo("Placeholder — awaiting clarification")]
    assert rg.evaluate(_EIGHT, new, "exclude Admin Panel!") == "placeholder_todos"


def test_placeholder_variants_rejected():
    for text in ("TBD", "to be determined later", "pending clarification",
                 "بانتظار التوضيح من العميل"):
        assert rg.evaluate(_EIGHT, [_todo(text)], "") == "placeholder_todos"


def test_too_short_todo_is_a_placeholder():
    assert rg.evaluate(_EIGHT, [_todo("fix scorm")], "") == "placeholder_todos"


def test_empty_regen_rejected():
    assert rg.evaluate(_EIGHT, [], "anything") == "empty"


def test_silent_hollowing_rejected():
    new = [_todo("One real and sufficiently descriptive work item here")]
    assert rg.evaluate(_EIGHT, new, "make it better please") == "hollowed"


def test_explicit_narrowing_passes():
    new = [_todo("One real and sufficiently descriptive work item here")]
    assert rg.evaluate(_EIGHT, new, "only do the backend API part") is None
    assert rg.evaluate(_EIGHT, new, "فقط الجزء الخاص بالباك اند") is None


def test_moderate_shrink_passes_without_intent():
    new = [_todo(f"Real remaining work item number {i} kept intact")
           for i in range(5)]
    assert rg.evaluate(_EIGHT, new, "tweak the wording") is None


def test_cancelled_prior_todos_dont_count():
    prior = _EIGHT[:3] + [_todo("cancelled one", state="cancelled")] * 5
    new = [_todo("One real and sufficiently descriptive work item here")]
    # live prior = 3 < threshold 4 → shrink guard stays out of the way
    assert rg.evaluate(prior, new, "no reduction words") is None


def test_small_specs_never_trip_shrinkage():
    prior = [_todo("Real work item number one, quite descriptive"),
             _todo("Real work item number two, quite descriptive")]
    new = [_todo("One real and sufficiently descriptive work item here")]
    assert rg.evaluate(prior, new, "merge them") is None


# ── build_draft_context ──────────────────────────────────────────────────


def test_draft_context_names_projects_and_bounds():
    todos = [_todo(f"Work item {i} with plenty of descriptive text " + "x" * 300,
                   pids=["p1"]) for i in range(25)]
    ctx = rg.build_draft_context(todos, {"p1": "Backend v1"})
    assert "CURRENT DRAFT SPEC" in ctx and "DELTA" in ctx
    assert "Backend v1" in ctx
    assert "+5 more todos" in ctx                      # 25 capped at 20
    assert max(len(line) for line in ctx.splitlines()) < 300  # per-todo cap


# ── rejection_message ────────────────────────────────────────────────────


def test_rejection_message_keeps_plan_and_lists_projects():
    msg = rg.rejection_message("placeholder_todos", 8, 1,
                               ["Backend v1", "B2b Servicee", "Student Portal"])
    assert "kept your previous plan" in msg
    assert "B2b Servicee" in msg                       # the catalog that was missing
    assert "placeholder" in msg.lower()


# ── wiring invariants ────────────────────────────────────────────────────


def test_orchestrator_wires_both_halves():
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    src = open(os.path.join(root, "v2/orchestration/spec_orchestrator.py"),
               encoding="utf-8").read()
    assert "revise_guard import build_draft_context" in src
    assert "revise_guard import evaluate, rejection_message" in src
    # The guard must fire BEFORE the old spec is superseded.
    assert src.index("revise_guard import evaluate") < src.index(
        'reopen_reason="customer_revise"')
