"""test_ungrounded_discovery_clarify — 2026-09-29.

Aya's certificate bug (SquadCode spec 22bfa28c): discovery came back
UNDER-GROUNDED — 0 findings, 0 plan, ``report.error`` set ("summary is
required …") — even though the v1API certificate code WAS indexed. That made
``_discovery_under_grounded`` True, but discovery emitted NO questions of its
own, so ``_clar_questions`` stayed empty and the emit gate in
``_run_discovery_phase`` (which REQUIRES a non-empty question set) silently did
not fire. The request fell through to a BLIND spec_gen that then died with the
opaque generic "Could not generate the spec / send a shorter version".

The fix: when discovery is under-grounded AND asked nothing, synthesise a
grounded, location-oriented fallback clarification so the customer gets ONE
answerable question ("point me at the page/flow") instead of a dead end.
Behaviour is unchanged for grounded reports and for the no-gap-with-names path.


The emit gate itself lives inline in the async ``_run_discovery_phase``; these
cover the two PURE methods that carry the fix — the under-grounded trigger and
the fallback question builder — plus the guarantee that an under-grounded
report now yields a non-empty, localized question set.
"""
from __future__ import annotations

from v2.agents.discovery.models import (
    ComponentInventoryItem,
    DiscoveryReport,
    DiscoveryStep,
)
from v2.orchestration.spec_orchestrator import SpecOrchestrator


def _orch() -> SpecOrchestrator:
    # wa_send is never called by the pure methods under test.
    return SpecOrchestrator(lambda *a, **k: None)


def _empty_report() -> DiscoveryReport:
    """Aya's exact shape: the model force-emitted on can_emit_report=true but
    produced nothing groundable, so the validator stamped ``error`` and there
    are no findings/plan — yet empirical confidence can still read high."""
    return DiscoveryReport(
        summary="",
        findings=[],
        plan=[],
        error="summary is required (no findings, plan, or analysis to derive from)",
        confidence=1.0,
    )


# ── the trigger: _discovery_under_grounded ───────────────────────────


def test_empty_report_with_error_is_under_grounded():
    # error set + no findings/plan → under-grounded even at confidence 1.0.
    assert _orch()._discovery_under_grounded(_empty_report()) is True


def test_low_confidence_no_grounding_is_under_grounded():
    r = DiscoveryReport(summary="", findings=[], plan=[], confidence=0.4)
    assert _orch()._discovery_under_grounded(r) is True


def test_report_with_plan_is_not_under_grounded():
    # A concrete plan step is grounding — spec_gen has something to lean on.
    r = DiscoveryReport(
        summary="", findings=[], plan=[DiscoveryStep(title="fix X")],
        error="", confidence=0.4,
    )
    assert _orch()._discovery_under_grounded(r) is False


# ── the message: _fallback_clarification_questions ───────────────────


def test_ungrounded_fallback_is_localized_not_generic():
    """Empty/under-grounded report → a location-oriented ask (the request is
    usually clear; discovery just couldn't localise it), NOT the cold
    'describe what to build' generic and NOT the no-gap 'already exists' one."""
    en = _orch()._fallback_clarification_questions(_empty_report(), "en")
    ar = _orch()._fallback_clarification_questions(_empty_report(), "ar")
    assert len(en) == 1 and "point me" in en[0].lower()
    assert "already exist" not in en[0]
    assert len(ar) == 1 and "الصفحة" in ar[0]
    # Arabic branch must not leak the English template.
    assert "point me" not in ar[0]


def test_no_gap_with_names_path_unchanged():
    """Regression: a no-actionable-gap report (named, all-complete inventory)
    still gets the 'maps to things that already exist' ask — the ungrounded
    branch must not steal it (names take precedence)."""
    r = DiscoveryReport(
        summary="",
        component_inventory=[
            ComponentInventoryItem(component="Certificates", status="complete"),
        ],
        plan=[],
        findings=[],
    )
    en = _orch()._fallback_clarification_questions(r, "en")
    assert "already exist" in en[0] and "Certificates" in en[0]
