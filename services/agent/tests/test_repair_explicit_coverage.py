"""repair_spec terminal: NEVER defer an EXPLICIT customer requirement
(2026-07-17 dumb-clarify incident, spec_fc60c92e).

When the only residual block is under-coverage of discovery gaps that map to the
customer's explicitly-stated asks, the funnel must SHIP the best plan rather than
ask the customer to approve including their own numbered points. Only
genuinely-adjacent discovered scope may still be offered for deferral.

The `explicit_classifier` closes over the request text (supplied by the
orchestrator, flag-gated there); None ⇒ legacy behaviour, proven unchanged.
"""
import pytest

from v2.orchestration import coverage_escalation as ce
from v2.validators import repair_spec

_REQUEST = ("ادارة التذاكر\n1- managing the ticket\n2- replies\n"
            "3- changing ticket status")


def _disc(inventory, affected=None):
    return {
        "discovery_affected_project_ids": affected or [],
        "discovery_component_inventory": inventory or [],
    }


def _classifier(request):
    return lambda comps: ce.classify_uncovered(request, comps)


@pytest.mark.asyncio
async def test_all_explicit_uncovered_ships_never_defers():
    # 1 unrelated todo + 2 gaps that ARE the customer's explicit asks → the
    # coverage validator blocks (partial coverage), but every uncovered item is
    # explicit, so the funnel ships instead of asking to defer.
    spec = {"todos": [{"title": "unrelated groundwork xyz",
                       "edit_project_ids": ["p1"]}], "coverage": []}
    disc = _disc([
        {"component": "managing the ticket", "status": "partial"},
        {"component": "changing ticket status", "status": "partial"},
    ], affected=["p1"])
    out = await repair_spec(spec_parsed=spec, discovery=disc, llm_repass=None,
                            explicit_classifier=_classifier(_REQUEST))
    assert out.action == "ship"
    assert any(r.startswith("explicit_coverage_shipped_not_deferred")
               for r in out.repairs_applied)


@pytest.mark.asyncio
async def test_legacy_clarifies_without_classifier():
    # Same spec, NO classifier → unchanged legacy behaviour (clarify), proving
    # the fix is opt-in and can't regress the default path.
    spec = {"todos": [{"title": "unrelated groundwork xyz",
                       "edit_project_ids": ["p1"]}], "coverage": []}
    disc = _disc([
        {"component": "managing the ticket", "status": "partial"},
        {"component": "changing ticket status", "status": "partial"},
    ], affected=["p1"])
    out = await repair_spec(spec_parsed=spec, discovery=disc, llm_repass=None)
    assert out.action == "clarify"
    assert out.residual


@pytest.mark.asyncio
async def test_mixed_clarifies_only_adjacent():
    # explicit ask + genuinely-adjacent discovered scope → clarify, but only the
    # ADJACENT item is offered for deferral; the explicit ask stays in scope.
    spec = {"todos": [{"title": "unrelated groundwork xyz",
                       "edit_project_ids": ["p1"]}], "coverage": []}
    disc = _disc([
        {"component": "managing the ticket", "status": "partial"},
        {"component": "analytics dashboard", "status": "missing"},
    ], affected=["p1"])
    out = await repair_spec(spec_parsed=spec, discovery=disc, llm_repass=None,
                            explicit_classifier=_classifier(_REQUEST))
    assert out.action == "clarify"
    assert any(r.startswith("explicit_kept_adjacent_clarified")
               for r in out.repairs_applied)
    # the residual violation lists ONLY the adjacent component
    resid = out.residual[0]
    uncov = (resid.details or {}).get("uncovered_components") or []
    assert uncov == ["analytics dashboard"]
    assert "managing the ticket" not in uncov


@pytest.mark.asyncio
async def test_all_adjacent_falls_through_to_legacy_clarify():
    # nothing the customer explicitly asked → the include/defer clarify is
    # legitimate (Magic Block case) and still fires.
    spec = {"todos": [{"title": "unrelated groundwork xyz",
                       "edit_project_ids": ["p1"]}], "coverage": []}
    disc = _disc([
        {"component": "analytics dashboard", "status": "missing"},
    ], affected=["p1"])
    out = await repair_spec(spec_parsed=spec, discovery=disc, llm_repass=None,
                            explicit_classifier=_classifier("fix the payment bug"))
    assert out.action == "clarify"
    assert out.residual
