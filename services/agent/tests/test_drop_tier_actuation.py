"""test_drop_tier_actuation.py — the drop tier finally DOES something.

2026-07-03 incident: spec_2038811e's 5 todos were all flagged
TODO_DUPLICATES_COMPLETE (drop severity) and the spec shipped with all
5 anyway — decide() computed `dropped` and no caller ever acted on it,
so the customer got a full do-over plan for PRs that were already open.

Pins the new contract:
  - decide(): drop-severity → `dropped` ONLY under strict enforcement;
    warn-enforced drop codes surface as warnings (visible, unactioned).
  - repair_spec(): strict-dropped todos are REMOVED from the shipped
    spec; when every todo is dropped, action == "clarify" with the
    honest "already built" question, never a do-over ship.
"""
from __future__ import annotations

import asyncio

import pytest

pytestmark = pytest.mark.unit

from v2.validators.gate import decide, enforcement_for
from v2.validators.repair import _ALREADY_COMPLETE_QUESTION, repair_spec
from v2.validators.spec_contract import Violation


def _dup(idx: int) -> Violation:
    return Violation(
        code="TODO_DUPLICATES_COMPLETE", severity="drop",
        message=f"todo {idx} duplicates complete component", todo_idx=idx,
    )


def _spec(n_todos: int) -> dict:
    return {
        "intent": "fix payment",
        "todos": [
            {"description": f"todo {i}", "project_ids": ["proj_a"]}
            for i in range(n_todos)
        ],
    }


# ── decide() semantics ───────────────────────────────────────────────

def test_duplicates_complete_is_strict_now():
    assert enforcement_for("TODO_DUPLICATES_COMPLETE") == "strict"
    # deliberately NOT promoted — earns strict on its own evidence
    assert enforcement_for("TODO_MISSING_REQUIRED_FIELD") == "warn"


def test_strict_drop_lands_in_dropped():
    d = decide([_dup(2)])
    assert d.ship is True
    assert d.dropped_todo_idxs == (2,)


def test_warn_enforced_drop_is_visible_but_unactioned(monkeypatch):
    monkeypatch.setenv("SQ_GATE_TODO_DUPLICATES_COMPLETE", "warn")
    d = decide([_dup(0)])
    assert d.ship is True
    assert d.dropped_todo_idxs == ()
    assert len(d.warned) == 1


def test_shadow_drop_stays_invisible(monkeypatch):
    monkeypatch.setenv("SQ_GATE_TODO_DUPLICATES_COMPLETE", "shadow")
    d = decide([_dup(0)])
    assert d.dropped_todo_idxs == ()
    assert not d.warned and len(d.shadowed) == 1


# ── repair_spec() actuation ──────────────────────────────────────────

def _run_repair(spec, inventory):
    discovery = {
        "discovery_component_inventory": inventory,
        "discovery_affected_project_ids": ["proj_a"],
    }
    return asyncio.run(repair_spec(spec_parsed=spec, discovery=discovery))


def _complete_component(name: str) -> dict:
    return {"component": name, "status": "complete", "notes": name}


def test_partial_duplicates_are_removed_from_shipped_spec():
    spec = _spec(3)
    # todo 0 verbatim-matches a complete component; 1 and 2 are novel
    spec["todos"][0]["description"] = "Rebuild the LeadEngine RateSystem exporter"
    inventory = [_complete_component("LeadEngine RateSystem exporter")]
    out = _run_repair(spec, inventory)
    assert out.action == "ship"
    descs = [t["description"] for t in out.spec_parsed["todos"]]
    assert "Rebuild the LeadEngine RateSystem exporter" not in descs
    assert len(descs) == 2
    assert any(r.startswith("dropped_todos:") for r in out.repairs_applied)


def test_all_duplicates_becomes_honest_clarify_not_a_do_over():
    spec = _spec(2)
    spec["todos"][0]["description"] = "Rebuild the LeadEngine RateSystem exporter"
    spec["todos"][1]["description"] = "Recreate the LeadEngine RateSystem exporter again"
    inventory = [_complete_component("LeadEngine RateSystem exporter")]
    out = _run_repair(spec, inventory)
    assert out.action == "clarify"
    assert out.question == _ALREADY_COMPLETE_QUESTION
    # the raw validator vocabulary never reaches the customer
    assert "TODO_DUPLICATES_COMPLETE" not in out.question


def test_clean_spec_ships_untouched():
    spec = _spec(2)
    out = _run_repair(spec, [])
    assert out.action == "ship"
    assert len(out.spec_parsed["todos"]) == 2
    assert not any(r.startswith("dropped_todos") for r in out.repairs_applied)
