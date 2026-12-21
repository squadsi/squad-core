"""Regression for the 2026-06-09 under-coverage decomposition bug.

What happened
=============
Magic Block spec (spec_a054f34d75364d7e) — customer asked for support
for 8 funnel step types (OptIn, Bridge, Booking, Sales, Checkout,
Upsell, Downsell, ThankYou). Discovery flagged 8 incomplete components
(plus 8 supporting items) in component_inventory. Spec generator
emitted ONLY 4 todos — Upsell, Downsell, and 4 supporting items were
silently dropped because they all live in the same project as the
addressed items, triggering Rule 12 (single-project merge).

Root cause
==========
Rule 12 ("merge same-project todos") was over-applied to independent
work. The customer was asking for N distinct additions (one per step
type), not a single migration touching multiple layers of one project.
The validator only fired the "zero todos" check — partial coverage
(M < N) silently slipped through.

Fix
===
1. New `coverage[]` field on submit_spec tool maps inventory items to
   todos (optional but encouraged via prompt).
2. New `INVENTORY_GAPS_PARTIALLY_COVERED` Violation in spec_contract
   validator. Two detection paths: strict (uses coverage[] when
   emitted) and heuristic (token overlap against todo descriptions).
3. New under-coverage backstop in spec_orchestrator forces regen with
   the dropped components listed.
4. Rule 12 reworded to exclude independent work (8 step types ARE
   independent; refactoring a payment flow across layers is not).

These tests pin all four pieces.
"""
from __future__ import annotations

import inspect

# ─────────────────────────────────────────────────────────────────────
# Schema — submit_spec.coverage field
# ─────────────────────────────────────────────────────────────────────

def test_submit_spec_tool_has_coverage_field():
    from v2.tool_schemas import SUBMIT_SPEC_TOOL
    props = SUBMIT_SPEC_TOOL["function"]["parameters"]["properties"]
    assert "coverage" in props, (
        "submit_spec schema no longer exposes `coverage` field — "
        "LLM has no schema-side signal to enumerate inventory items"
    )
    cov = props["coverage"]
    assert cov["type"] == "array"
    item_props = cov["items"]["properties"]
    assert "component" in item_props
    assert "status" in item_props
    assert "addressed_by_todo" in item_props
    assert "skip_reason" in item_props
    # Status enum must include the 4 inventory states
    assert set(item_props["status"]["enum"]) == {
        "partial", "missing", "broken", "complete",
    }


def test_coverage_field_description_mentions_validator():
    """The schema description must tell the LLM the validator will
    reject incomplete coverage. Schema descriptions reach reasoning
    models more reliably than prompt rules buried deep in instructions."""
    from v2.tool_schemas import SUBMIT_SPEC_TOOL
    desc = SUBMIT_SPEC_TOOL["function"]["parameters"]["properties"]["coverage"]["description"]
    assert "validator" in desc.lower() or "reject" in desc.lower()
    assert "inventory" in desc.lower()


# ─────────────────────────────────────────────────────────────────────
# Validator — INVENTORY_GAPS_PARTIALLY_COVERED detection
# ─────────────────────────────────────────────────────────────────────

def test_partial_coverage_caught_via_coverage_field():
    """When the spec emits coverage[] explicitly, the validator does
    a strict per-gap check: every partial/broken/missing inventory
    item must have a coverage entry with addressed_by_todo non-empty,
    AND the named title must match an existing todo."""
    from v2.validators import validate_spec_contract

    inventory = [
        {"component": "OptIn step recipe",   "status": "partial"},
        {"component": "Bridge step recipe",  "status": "partial"},
        {"component": "Booking step recipe", "status": "missing"},
        {"component": "Upsell step recipe",  "status": "partial"},
        {"component": "Downsell step recipe","status": "partial"},
    ]
    spec = {
        "todos": [
            {"title": "Complete OptIn recipe", "description": "..."},
            {"title": "Separate Bridge recipe", "description": "..."},
            {"title": "Add Booking recipe", "description": "..."},
            {"title": "Add Booking hydrator", "description": "..."},
        ],
        # Coverage only mentions 3 of 5 gaps — Upsell, Downsell uncovered
        "coverage": [
            {"component": "OptIn step recipe",
             "status": "partial",
             "addressed_by_todo": "Complete OptIn recipe"},
            {"component": "Bridge step recipe",
             "status": "partial",
             "addressed_by_todo": "Separate Bridge recipe"},
            {"component": "Booking step recipe",
             "status": "missing",
             "addressed_by_todo": "Add Booking recipe"},
        ],
    }
    violations = validate_spec_contract(
        spec_parsed=spec,
        inventory=inventory,
        affected_project_ids=[],
    )
    codes = [v.code for v in violations]
    assert "INVENTORY_GAPS_PARTIALLY_COVERED" in codes
    v = next(v for v in violations if v.code == "INVENTORY_GAPS_PARTIALLY_COVERED")
    assert v.severity == "block"
    assert v.details["detection_path"] == "coverage_field"
    assert v.details["uncovered_count"] == 2
    assert any("Upsell" in c for c in v.details["uncovered_components"])
    assert any("Downsell" in c for c in v.details["uncovered_components"])


def test_partial_coverage_caught_via_heuristic_when_coverage_omitted():
    """Fallback path: coverage[] absent. Token-overlap heuristic
    catches the Magic Block shape — distinctive tokens like 'Upsell'
    don't appear in any todo description."""
    from v2.validators import validate_spec_contract

    inventory = [
        {"component": "FunnelComposerService Upsell recipe",
         "status": "partial",
         "notes": "Upsell merged with Downsell in same case"},
        {"component": "FunnelComposerService Downsell recipe",
         "status": "partial",
         "notes": "Downsell shares case with Upsell"},
        {"component": "FunnelComposerService Booking recipe",
         "status": "missing",
         "notes": "Booking falls to default case"},
    ]
    spec = {
        "todos": [
            {"title": "Add Booking recipe",
             "description": "Add Booking case to BuildStepRecipe with runner contract and tools"},
        ],
        # NO coverage field — forces the heuristic path
    }
    violations = validate_spec_contract(
        spec_parsed=spec,
        inventory=inventory,
        affected_project_ids=[],
    )
    under = [v for v in violations if v.code == "INVENTORY_GAPS_PARTIALLY_COVERED"]
    assert under, (
        "Heuristic path failed to detect Upsell/Downsell dropped from the spec"
    )
    v = under[0]
    assert v.details["detection_path"] == "token_heuristic"
    assert v.details["uncovered_count"] >= 2


def test_full_coverage_passes_validation():
    """Negative test: every gap mapped to a todo → no violation."""
    from v2.validators import validate_spec_contract

    inventory = [
        {"component": "Component A", "status": "partial"},
        {"component": "Component B", "status": "missing"},
    ]
    spec = {
        "todos": [
            {"title": "Complete Component A", "description": "..."},
            {"title": "Build Component B", "description": "..."},
        ],
        "coverage": [
            {"component": "Component A", "status": "partial",
             "addressed_by_todo": "Complete Component A"},
            {"component": "Component B", "status": "missing",
             "addressed_by_todo": "Build Component B"},
        ],
    }
    violations = validate_spec_contract(
        spec_parsed=spec,
        inventory=inventory,
        affected_project_ids=[],
    )
    codes = [v.code for v in violations]
    assert "INVENTORY_GAPS_PARTIALLY_COVERED" not in codes
    assert "INVENTORY_GAPS_WITH_ZERO_TODOS" not in codes


def test_no_violations_when_inventory_empty():
    """Spec without discovery context should not trip the under-
    coverage validator. The whole detector is gated on `gaps` being
    non-empty."""
    from v2.validators import validate_spec_contract

    spec = {"todos": [{"title": "Do thing", "description": "Do the thing"}]}
    violations = validate_spec_contract(
        spec_parsed=spec, inventory=[], affected_project_ids=[],
    )
    assert not any(
        v.code == "INVENTORY_GAPS_PARTIALLY_COVERED"
        for v in violations
    )


def test_coverage_addressed_by_unknown_todo_caught():
    """A coverage entry that names a todo title NOT in todos[] is
    treated as uncovered. Catches the case where the LLM hallucinates
    a coverage entry without actually emitting the matching todo."""
    from v2.validators import validate_spec_contract

    inventory = [{"component": "Component X", "status": "partial"}]
    spec = {
        "todos": [
            {"title": "Some unrelated todo", "description": "..."},
        ],
        "coverage": [
            {"component": "Component X", "status": "partial",
             "addressed_by_todo": "Fix Component X"},  # ← title doesn't exist
        ],
    }
    violations = validate_spec_contract(
        spec_parsed=spec, inventory=inventory, affected_project_ids=[],
    )
    under = [v for v in violations if v.code == "INVENTORY_GAPS_PARTIALLY_COVERED"]
    assert under
    # The detail should mention the dangling reference
    assert any(
        "does not match" in c or "Component X" in c
        for c in under[0].details["uncovered_components"]
    )


# ─────────────────────────────────────────────────────────────────────
# Prompt — Rule 12 must distinguish independent vs same-logical-change
# ─────────────────────────────────────────────────────────────────────

def test_prompt_rule_12_distinguishes_independent_work():
    """The same-project merge rule must explicitly say it does NOT
    apply to independent additions/completions across different
    artifacts. Pre-fix the rule just said 'merge same-project todos'
    with no carve-out — that collapsed 8 Magic-Block step types into
    4 todos.

    2026-06-10: spec_generator prompt was rewritten; the rule lives
    under a new heading and uses different phrasing. Test relaxed to
    pin the SEMANTIC carve-out without requiring the exact pre-fix
    wording."""
    from v2.agents import spec_generator
    src = inspect.getsource(spec_generator)
    # The merge rule must mention the SAME LOGICAL CHANGE qualifier
    # somewhere in the prompt.
    assert "logical change" in src.lower(), (
        "spec_generator prompt no longer mentions 'logical change' — "
        "the carve-out scoping the merge rule to migrations/refactors "
        "was dropped. Magic-Block-style 8 step types will collapse "
        "back to 4 todos."
    )
    # The carve-out must explicitly say independent work doesn't merge
    assert (
        "do not merge independent" in src.lower()
        or "merge independent work" in src.lower()
        or "independent additions" in src.lower()
        or "8 step types in the magic block" in src.lower()
    ), (
        "spec_generator prompt missing the explicit DO-NOT-MERGE-"
        "INDEPENDENT-WORK carve-out — 8 step types collapse to 4 "
        "todos without it."
    )
    # Examples (8 step types, entity types, CRUD pages) must be present
    assert (
        "step type" in src.lower()
        or "entity type" in src.lower()
        or "CRUD page" in src
    ), (
        "spec_generator prompt missing the enumerated-list examples "
        "(step types / entity types / CRUD pages). These teach the "
        "LLM what counts as independent work vs same logical change."
    )


def test_prompt_mentions_coverage_field():
    """The prompt must tell the LLM to emit `coverage[]` when
    discovery's component_inventory is present. Without this hint, the
    LLM sees the schema field but doesn't know WHEN to use it."""
    from v2.agents import spec_generator
    src = inspect.getsource(spec_generator)
    # The mention must be near the component_inventory discussion
    inv_idx = src.find("component_inventory")
    assert inv_idx >= 0
    # Within 4000 chars after the first inventory mention, find coverage
    window = src[inv_idx: inv_idx + 4000]
    assert "coverage" in window.lower(), (
        "Prompt doesn't tell LLM to emit coverage[] when "
        "component_inventory is present"
    )
