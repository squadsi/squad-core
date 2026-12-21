"""test_actionability_bail — 2026-06-22.

Phase-1 guard for the 'canceled' incident (spec c4a6ee25): a bare /
ambiguous request whose discovery report grounds to ONLY already-complete
components. spec_gen was guaranteed to emit 0 todos, yet the orchestrator
ran the full model chain (glm-5.2 → kimi-k2.7-code ×2 → deepseek-v4-pro,
~8 min, 4 low-confidence attempts) before returning an empty spec.

`SpecOrchestrator._request_has_no_actionable_gap` short-circuits that:
when every inventoried component is `complete` and there is no plan, there
is no derivable CREATE/FIX/COMPLETE todo — so we bail to a grounded
clarification instead of grinding the chain.

The method is pure (reads only the report + SQ_ACTIONABILITY_BAIL); tested
directly on a constructed orchestrator with hand-built reports.
"""
from __future__ import annotations

import os

from v2.agents.discovery.models import (
    ComponentInventoryItem,
    DiscoveryReport,
    DiscoveryStep,
)
from v2.orchestration.spec_orchestrator import SpecOrchestrator


def _orch() -> SpecOrchestrator:
    # wa_send is never called by the pure methods under test.
    return SpecOrchestrator(lambda *a, **k: None)


def _report(statuses, *, plan=False) -> DiscoveryReport:
    return DiscoveryReport(
        summary="x",
        component_inventory=[
            ComponentInventoryItem(component=f"c{i}", status=s)
            for i, s in enumerate(statuses)
        ],
        plan=[DiscoveryStep(title="do x")] if plan else [],
    )


def test_all_complete_no_plan_is_unactionable():
    """The 'canceled' shape: every piece already exists, nothing to build."""
    assert _orch()._request_has_no_actionable_gap(_report(["complete", "complete"])) is True


def test_one_missing_is_actionable():
    assert _orch()._request_has_no_actionable_gap(_report(["complete", "missing"])) is False


def test_partial_or_broken_is_actionable():
    assert _orch()._request_has_no_actionable_gap(_report(["partial"])) is False
    assert _orch()._request_has_no_actionable_gap(_report(["broken"])) is False


def test_all_complete_but_plan_present_is_actionable():
    """A plan means there IS work to do even if inventory reads complete."""
    assert _orch()._request_has_no_actionable_gap(_report(["complete"], plan=True)) is False


def test_empty_inventory_is_not_flagged():
    """No inventory → don't bail here (the under-grounded gate owns that)."""
    assert _orch()._request_has_no_actionable_gap(_report([])) is False


def test_kill_switch_disables_bail():
    prev = os.environ.get("SQ_ACTIONABILITY_BAIL")
    os.environ["SQ_ACTIONABILITY_BAIL"] = "off"
    try:
        assert _orch()._request_has_no_actionable_gap(_report(["complete"])) is False
    finally:
        if prev is None:
            os.environ.pop("SQ_ACTIONABILITY_BAIL", None)
        else:
            os.environ["SQ_ACTIONABILITY_BAIL"] = prev


def test_fallback_questions_grounded_and_localized():
    rep = _report(["complete", "complete"])
    en = _orch()._fallback_clarification_questions(rep, "en")
    ar = _orch()._fallback_clarification_questions(rep, "ar")
    assert len(en) == 1 and "c0" in en[0] and "already exist" in en[0]
    assert len(ar) == 1 and "c0" in ar[0]
    # Arabic branch must not emit the English template.
    assert "already exist" not in ar[0]


def test_fallback_questions_without_names():
    # No components AND no findings/plan → under-grounded shape: since
    # 2026-09-29 (Aya's cert bug) this returns a location-oriented ask
    # ("point me at the page/flow") rather than the cold "describe what to
    # build" generic — the request is usually clear, discovery just couldn't
    # localise it. See test_ungrounded_discovery_clarify.
    rep = _report([])
    en = _orch()._fallback_clarification_questions(rep, "en")
    assert len(en) == 1 and "point me" in en[0].lower()
