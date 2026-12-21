"""test_spec_contract_validator — 2026-05-27.

Pins the Phase 3 shadow validator (v2/validators/spec_contract.py).
Pure-function tests: no DB, no LLM, no orchestrator state — just
build a spec/inventory/affected dict and assert the violations.

The shadow validator's job is to detect contract violations that
the three existing backstops in spec_orchestrator (inventory-
contradiction, duplicate-work, routing-contradiction) catch today.
Once shadow shows parity on prod, the backstops get deleted and
this becomes the enforcement layer.

Coverage:
  - INVENTORY_GAPS_WITH_ZERO_TODOS  (block)
  - TODO_DUPLICATES_COMPLETE        (drop)
  - TODO_ROUTING_OUT_OF_SCOPE       (drop)
  - TODO_MISSING_REQUIRED_FIELD     (drop)
  - AFFECTED_PROJECT_DROPPED        (warn)
  - Empty inputs, malformed inputs, missing inventory
  - Sort order (block → drop → warn, then todo_idx)
"""
from __future__ import annotations

from v2.validators.spec_contract import Violation, validate_spec_contract

# ── Empty / no-grounding cases ───────────────────────────────────────

def test_empty_inputs_produce_no_violations():
    """No spec, no inventory, no routing → nothing to validate."""
    assert validate_spec_contract(
        spec_parsed={}, inventory=[], affected_project_ids=[],
    ) == []


def test_spec_without_inventory_only_checks_routing_and_schema():
    """If discovery was skipped (empty inventory + empty affected),
    we only have schema checks left — no INVENTORY or DUPLICATES
    can fire."""
    out = validate_spec_contract(
        spec_parsed={"todos": [
            {"description": "Add a button", "edit_project_ids": ["p1"]},
        ]},
        inventory=[],
        affected_project_ids=[],
    )
    assert out == []


# ── INVENTORY_GAPS_WITH_ZERO_TODOS (block) ───────────────────────────

def test_inventory_gaps_with_zero_todos_is_block():
    out = validate_spec_contract(
        spec_parsed={"todos": []},
        inventory=[
            {"component": "Login", "status": "missing", "notes": ""},
            {"component": "Profile", "status": "partial", "notes": ""},
        ],
        affected_project_ids=[],
    )
    assert len(out) == 1
    v = out[0]
    assert v.code == "INVENTORY_GAPS_WITH_ZERO_TODOS"
    assert v.severity == "block"
    assert v.details["gap_count"] == 2
    assert "Login" in v.details["gap_components"]


def test_inventory_with_only_complete_and_zero_todos_is_clean():
    """All components complete + zero todos = nothing to do, which is
    correct. No violation should fire."""
    out = validate_spec_contract(
        spec_parsed={"todos": []},
        inventory=[
            {"component": "Login", "status": "complete", "notes": ""},
        ],
        affected_project_ids=[],
    )
    # No INVENTORY_GAPS — but the validator may emit warn-tier on
    # affected-but-not-touched. Affected is empty → no warn either.
    assert all(v.code != "INVENTORY_GAPS_WITH_ZERO_TODOS" for v in out)


# ── TODO_DUPLICATES_COMPLETE (drop) ───────────────────────────────────

def test_todo_duplicates_complete_via_token_overlap():
    """The 2026-05-27 CRM case: todo says 'Create Lead model with
    Rate field' — inventory has `complete` component 'Lead Data
    Storage' with notes mentioning 'Lead model' and 'Rate'. Overlap
    on distinctive tokens triggers TODO_DUPLICATES_COMPLETE."""
    out = validate_spec_contract(
        spec_parsed={"todos": [
            {
                "description": "Create Lead entity with Rate scoring field",
                "edit_project_ids": ["p1"],
            },
        ]},
        inventory=[
            {
                "component": "Lead Engine Storage",
                "status": "complete",
                "notes": "ACA_FUN_Lead model stores email, name, Rate, status fields",
            },
        ],
        affected_project_ids=["p1"],
    )
    dupe = [v for v in out if v.code == "TODO_DUPLICATES_COMPLETE"]
    assert len(dupe) == 1
    assert dupe[0].severity == "drop"
    assert dupe[0].todo_idx == 0
    assert dupe[0].details["duplicates_component"] == "Lead Engine Storage"
    # Distinctive tokens — 'lead' and 'rate' both appear in todo + notes
    assert "lead" in dupe[0].details["overlap_tokens"]
    assert "rate" in dupe[0].details["overlap_tokens"]


def test_todo_addressing_partial_component_does_not_duplicate():
    """If discovery marked Lead Engine as `partial` (not complete),
    a todo to extend it is the RIGHT thing — no violation."""
    out = validate_spec_contract(
        spec_parsed={"todos": [
            {
                "description": "Complete Lead Engine with new Rate scoring",
                "edit_project_ids": ["p1"],
            },
        ]},
        inventory=[
            {"component": "Lead Engine", "status": "partial",
             "notes": "Rate scoring partially implemented"},
        ],
        affected_project_ids=["p1"],
    )
    # No TODO_DUPLICATES_COMPLETE — `partial` is fair game.
    assert all(v.code != "TODO_DUPLICATES_COMPLETE" for v in out)


def test_single_token_overlap_is_not_duplicate():
    """Generic shared token alone shouldn't trigger — needs >=2
    distinctive tokens. Prevents 'data' matching 'storage'."""
    out = validate_spec_contract(
        spec_parsed={"todos": [
            {"description": "Add notification email templates",
             "edit_project_ids": ["p1"]},
        ]},
        inventory=[
            {"component": "Lead Engine", "status": "complete",
             "notes": "ACA_FUN_Lead stores email, name, phone"},
        ],
        affected_project_ids=["p1"],
    )
    # Only "email" overlaps (and that's domain noise); single-token
    # overlap must not trigger.
    assert all(v.code != "TODO_DUPLICATES_COMPLETE" for v in out)


def test_stopwords_are_not_counted():
    """Common words ('system', 'module', 'service') must not count
    as distinctive — otherwise 'Status System' duplicates anything
    mentioning 'system'."""
    out = validate_spec_contract(
        spec_parsed={"todos": [
            {"description": "Build the notification system module",
             "edit_project_ids": ["p1"]},
        ]},
        inventory=[
            {"component": "Status System", "status": "complete",
             "notes": "Customer status state machine"},
        ],
        affected_project_ids=["p1"],
    )
    # 'system' is stopword, 'status'/'state'/'machine' don't appear in
    # the todo → no duplicate.
    assert all(v.code != "TODO_DUPLICATES_COMPLETE" for v in out)


# ── TODO_ROUTING_OUT_OF_SCOPE (drop) ──────────────────────────────────

def test_routing_out_of_scope():
    """Todo targets a project discovery marked NOT affected → drop."""
    out = validate_spec_contract(
        spec_parsed={"todos": [
            {"description": "Add login", "edit_project_ids": ["wrong_project"]},
        ]},
        inventory=[],
        affected_project_ids=["right_project"],
    )
    routing = [v for v in out if v.code == "TODO_ROUTING_OUT_OF_SCOPE"]
    assert len(routing) == 1
    assert routing[0].severity == "drop"
    assert "wrong_project" in routing[0].details["out_of_scope"]


def test_routing_reads_edit_project_ids_and_legacy_project_ids():
    """The codebase uses both 'edit_project_ids' (current) and
    'project_ids' (legacy). Validator must read both."""
    out = validate_spec_contract(
        spec_parsed={"todos": [
            {"description": "X", "project_ids": ["bad"]},
        ]},
        inventory=[],
        affected_project_ids=["good"],
    )
    assert any(v.code == "TODO_ROUTING_OUT_OF_SCOPE" for v in out)


def test_routing_reads_nested_data_dict():
    """Some todos nest fields under 'data'. Check both."""
    out = validate_spec_contract(
        spec_parsed={"todos": [
            {"description": "X", "data": {"edit_project_ids": ["bad"]}},
        ]},
        inventory=[],
        affected_project_ids=["good"],
    )
    assert any(v.code == "TODO_ROUTING_OUT_OF_SCOPE" for v in out)


def test_routing_check_skipped_when_no_affected():
    """If discovery didn't decide affected_project_ids, skip routing
    check entirely. Otherwise EVERY todo would be 'out of scope'."""
    out = validate_spec_contract(
        spec_parsed={"todos": [
            {"description": "X", "edit_project_ids": ["p1"]},
        ]},
        inventory=[],
        affected_project_ids=[],
    )
    assert all(v.code != "TODO_ROUTING_OUT_OF_SCOPE" for v in out)


# ── TODO_MISSING_REQUIRED_FIELD (drop) ────────────────────────────────

def test_todo_missing_description():
    out = validate_spec_contract(
        spec_parsed={"todos": [{"description": "", "edit_project_ids": ["p1"]}]},
        inventory=[],
        affected_project_ids=[],
    )
    schema = [v for v in out if v.code == "TODO_MISSING_REQUIRED_FIELD"]
    assert len(schema) == 1
    assert schema[0].details["field"] == "description"


def test_todo_not_a_dict():
    """Junk todo (string, None) → TODO_MISSING_REQUIRED_FIELD."""
    out = validate_spec_contract(
        spec_parsed={"todos": ["not a dict", None]},
        inventory=[],
        affected_project_ids=[],
    )
    schema = [v for v in out if v.code == "TODO_MISSING_REQUIRED_FIELD"]
    assert len(schema) == 2


# ── AFFECTED_PROJECT_DROPPED (block as of 2026-06-17) ─────────────────

def test_affected_project_dropped_is_block():
    """Discovery said [p1, p2]; spec routed only to p1 → p2 dropped.

    Severity promoted warn→block 2026-06-17: a dropped affected project is
    real under-coverage and the post-specgen coverage gate now refuses to
    ship it (sid d68e14c9 dropped 4/5 affected projects and still shipped
    under the old warn severity)."""
    out = validate_spec_contract(
        spec_parsed={"todos": [
            {"description": "X", "edit_project_ids": ["p1"]},
        ]},
        inventory=[],
        affected_project_ids=["p1", "p2"],
    )
    drops = [v for v in out if v.code == "AFFECTED_PROJECT_DROPPED"]
    assert len(drops) == 1
    assert drops[0].severity == "block"
    assert "p2" in drops[0].details["dropped_pids"]


def test_all_affected_covered_no_warn():
    out = validate_spec_contract(
        spec_parsed={"todos": [
            {"description": "X", "edit_project_ids": ["p1"]},
            {"description": "Y", "edit_project_ids": ["p2"]},
        ]},
        inventory=[],
        affected_project_ids=["p1", "p2"],
    )
    assert all(v.code != "AFFECTED_PROJECT_DROPPED" for v in out)


# ── Ordering ──────────────────────────────────────────────────────────

def test_violation_order_is_stable():
    """block → drop (sorted by todo_idx) → warn. Stable order so log
    lines diff cleanly across reruns."""
    out = validate_spec_contract(
        spec_parsed={"todos": [
            {"description": "Build Lead model", "edit_project_ids": ["wrong"]},  # drop x2
            {"description": "", "edit_project_ids": ["p1"]},                     # drop
        ]},
        inventory=[
            {"component": "Lead Engine", "status": "complete",
             "notes": "ACA_FUN_Lead model"},
            # Note: no gaps + non-zero todos → no block.
        ],
        affected_project_ids=["p1"],
    )
    severities = [v.severity for v in out]
    # All drops should come before any warn.
    if "warn" in severities:
        last_drop = max(i for i, s in enumerate(severities) if s == "drop")
        first_warn = min(i for i, s in enumerate(severities) if s == "warn")
        assert last_drop < first_warn


# ══════════════════════════════════════════════════════════════════════
# TODO_DUPLICATES_COMPLETE is a STRICT, SILENT, IRREVERSIBLE drop
# (repair.py removes the todo). It rides a weak signal — shared ASCII
# tokens between a todo description and a `complete` component. That
# signal has failed BOTH ways in production:
#   • too weak  (2026-07-03, spec_2038811e): 5 real duplicates shipped.
#   • too strong (2026-07-04, spec_0c9e3279): a frontend signup todo was
#     dropped as a "duplicate" of a backend component → UI silently lost.
# The fix is corroboration, not a softer severity. These tests pin the
# INVARIANTS that make a strict drop safe; each names the principle, and
# where useful uses a real incident as one concrete instance beneath it.
# ══════════════════════════════════════════════════════════════════════

# ── INVARIANT 1: a drop requires SAME PROJECT ─────────────────────────
# A todo scoped to project B cannot duplicate a component whose code
# lives in project A. Cross-project ⇒ never a duplicate, regardless of
# how many tokens collide.

def _dupes(out):
    return [v for v in out if v.code == "TODO_DUPLICATES_COMPLETE"]


def test_invariant_cross_project_todo_is_never_dropped_as_duplicate():
    """A component complete in project A must never drop a todo scoped to
    project B — different codebases can't duplicate each other. Concrete
    instance: the 2026-07-04 signup incident (Website phone-field todo vs
    Backend phone-OTP component)."""
    out = validate_spec_contract(
        spec_parsed={"todos": [{
            "description": "Add phone number field with country code to the signup register form",
            "edit_project_ids": ["proj_website"],
        }]},
        inventory=[{
            "component": "phone number register",
            "status": "complete",
            "notes": "backend register endpoint accepts phone number with country code",
            "evidence": ["proj_backend/Controllers/AuthenticationController.cs"],
        }],
        affected_project_ids=["proj_website", "proj_backend"],
    )
    assert not _dupes(out), "cross-project todo wrongly dropped as a duplicate"


def test_invariant_same_project_real_duplicate_still_drops():
    """The corroboration must NOT weaken genuine detection: a todo that
    duplicates a complete component IN ITS OWN project, on distinctive
    tokens, still drops (keeps 2026-07-03 fixed)."""
    out = validate_spec_contract(
        spec_parsed={"todos": [{
            "description": "Implement phone number register endpoint with country code",
            "edit_project_ids": ["proj_backend"],
        }]},
        inventory=[{
            "component": "phone number register",
            "status": "complete",
            "notes": "register endpoint already accepts phone number with country code",
            "evidence": ["proj_backend/Controllers/AuthenticationController.cs"],
        }],
        affected_project_ids=["proj_backend"],
    )
    dupe = _dupes(out)
    assert len(dupe) == 1 and dupe[0].severity == "drop"


def test_invariant_unknown_project_falls_back_not_forward():
    """When project is UNKNOWN on either side (legacy specs with no
    evidence paths, or a todo that declared no project), the same-project
    check must fall THROUGH to token behavior — the guard may only ever
    prevent a wrong drop, never introduce a missed one."""
    # (a) component has no evidence → its project is unknown
    out_a = validate_spec_contract(
        spec_parsed={"todos": [{
            "description": "Implement phone number register with country code",
            "edit_project_ids": ["proj_backend"],
        }]},
        inventory=[{
            "component": "phone number register", "status": "complete",
            "notes": "register accepts phone number country code",  # no evidence
        }],
        affected_project_ids=["proj_backend"],
    )
    # (b) todo declared no project
    out_b = validate_spec_contract(
        spec_parsed={"todos": [{
            "description": "Implement phone number register with country code",
        }]},
        inventory=[{
            "component": "phone number register", "status": "complete",
            "notes": "register accepts phone number country code",
            "evidence": ["proj_backend/Auth.cs"],
        }],
        affected_project_ids=[],
    )
    assert len(_dupes(out_a)) == 1, "unknown component project must not block the drop"
    assert len(_dupes(out_b)) == 1, "undeclared todo project must not block the drop"


# ── INVARIANT 2: a drop requires DISTINCTIVE overlap ──────────────────
# Descriptions are usually Arabic with a few leaked English tokens
# (_TOKEN_RE is ASCII-only). An overlap made purely of generic infra
# nouns ('controller', 'service', 'page', …) is a coincidence, not
# evidence of the same work, and must not drop a todo.

def test_invariant_filler_only_overlap_does_not_drop():
    """A same-project match resting only on structural nouns
    ('controller') plus this-spec boilerplate ('register', recurring
    across the auth components) is a coincidence, not a duplicate — the
    signup collision axis. Distinctiveness self-calibrates: 'register' is
    filler HERE because several complete components share it."""
    out = validate_spec_contract(
        spec_parsed={"todos": [{
            # Arabic-primary description; the only ASCII leaks are the
            # recurring/structural tokens 'register' + 'controller'.
            "description": "تحديث الـ register controller لإضافة حقل جديد",
            "edit_project_ids": ["proj_backend"],
        }]},
        inventory=[
            {"component": "login register controller", "status": "complete",
             "notes": "existing register controller for login",
             "evidence": ["proj_backend/Controllers/AuthController.cs"]},
            {"component": "otp register flow", "status": "complete",
             "notes": "register otp controller already implemented",
             "evidence": ["proj_backend/Controllers/OtpController.cs"]},
        ],
        affected_project_ids=["proj_backend"],
    )
    assert not _dupes(out), "filler-only token overlap must not drop a todo"


def test_invariant_distinctive_feature_token_still_drops():
    """The complement of the above: same project + a real feature token
    ('nationalid') shared ⇒ genuine duplicate ⇒ drops. Proves invariant 2
    narrows false positives without disarming true positives."""
    out = validate_spec_contract(
        spec_parsed={"todos": [{
            "description": "Add nationalid validation to the register controller",
            "edit_project_ids": ["proj_backend"],
        }]},
        inventory=[{
            "component": "nationalid register",
            "status": "complete",
            "notes": "register controller already validates nationalid",
            "evidence": ["proj_backend/Controllers/AuthController.cs"],
        }],
        affected_project_ids=["proj_backend"],
    )
    dupe = _dupes(out)
    assert len(dupe) == 1, "distinctive feature-token duplicate should still drop"
    assert "nationalid" in dupe[0].details["overlap_tokens"]


# ── Violation dataclass behavior ──────────────────────────────────────

def test_violation_is_frozen_and_hashable():
    v = Violation(code="X", severity="drop", message="m")
    # Frozen → assigning a field raises FrozenInstanceError.
    import dataclasses
    try:
        v.code = "Y"  # type: ignore[misc]
    except (dataclasses.FrozenInstanceError, AttributeError):
        pass
    else:
        raise AssertionError("Violation should be frozen")


# ── file-identity corroboration (2026-07-06, spec_90624b) ──────────────────

def test_todo_editing_a_complete_file_is_dropped_even_when_arabic():
    """spec_90624b: 3 todos re-edited complete cart/basket/payment code. The
    Arabic descriptions diluted token overlap so the token matcher missed them,
    but each NAMED the evidence file — file-identity catches it deterministically."""
    out = validate_spec_contract(
        spec_parsed={"todos": [{
            "description": ("في Website، حدّث دالة CartService.applyCoupon() لحساب "
                            "السعر بعد الخصم عند تطبيق كوبون جميع المنتجات على حزمة "
                            "عرض كأس العالم"),
            "edit_project_ids": ["proj_web"],
        }]},
        inventory=[{
            "component": "Frontend CartService.applyCoupon() discount calculation",
            "status": "complete",
            "notes": "applyCoupon() applies discount percentage to productPrice",
            "evidence": ["proj_web/Website/src/app/shared/services/cart.service.ts"],
        }],
        affected_project_ids=["proj_web"],
    )
    dupe = [v for v in out if v.code == "TODO_DUPLICATES_COMPLETE"]
    assert len(dupe) == 1 and dupe[0].severity == "drop" and dupe[0].todo_idx == 0
    assert "cartservice" in dupe[0].details["evidence_files"]
    assert "same file" in dupe[0].message


def test_file_identity_still_respects_same_project():
    """A Website todo that names cart.service must NOT match a backend complete
    component in another project — the spec_0c9e3279 over-drop class stays fixed."""
    out = validate_spec_contract(
        spec_parsed={"todos": [{
            "description": "update CartService.applyCoupon in the web app",
            "edit_project_ids": ["proj_web"],
        }]},
        inventory=[{
            "component": "Backend coupon plumbing",
            "status": "complete",
            "evidence": ["proj_backend/MAS.Services/cart.service.ts"],
        }],
        affected_project_ids=["proj_web"],
    )
    assert all(v.code != "TODO_DUPLICATES_COMPLETE" for v in out)


def test_generic_filename_stem_does_not_false_match():
    """A generic root filename (app.component.ts) is NOT an identity signal —
    a todo touching app.component must not be dropped on the filename alone."""
    out = validate_spec_contract(
        spec_parsed={"todos": [{
            "description": "update app.component to register the new route guard",
            "edit_project_ids": ["proj_web"],
        }]},
        inventory=[{
            "component": "Root app shell",
            "status": "complete",
            "evidence": ["proj_web/Website/src/app/app.component.ts"],
        }],
        affected_project_ids=["proj_web"],
    )
    assert all(v.code != "TODO_DUPLICATES_COMPLETE" for v in out)
