"""Regression for the 2026-06-06 contracts root-cause fix.

Phase 8 was built to STOP cross-project drift on multi-project specs.
The 2026-06-04 audit found 0/5 multi-project specs had contracts —
Phase 8 inert in prod. My 2026-06-05 strict-reject gate fired the
WRONG message at the customer ("name the endpoint"). On 2026-06-06
the founder rightly pointed out: the gate should keep working, but
the CUSTOMER must never see endpoint-talk; the system must work
harder to produce contracts internally.

Three-layer fix:

  (A) Hard validate in `_validate_spec_json` — multi-project + empty
      contracts returns (False, "multi_project_requires_contracts...").
      Chain walker treats this as parse-failure → walks to next model.

  (B) `_build_api_boundaries_hint` extracts producer/consumer signals
      from discovery_summary and prepends a structured "API
      BOUNDARIES DETECTED — CONTRACTS MANDATORY" block at the TOP of
      the user prompt. Discovery already named "Backend V1 provides
      the API, Main App renders" in session 452c1b14; this surfaces
      that signal where the model can't miss it.

  (C) generate_spec's soft re-prompt path now returns ok=False with
      `multi_project_requires_contracts` instead of shipping empty
      contracts. The outer orchestrator chain walks; if every model
      fails, classifier maps to error_spec_needs_clarification so
      the customer sees a gentle "still working on cross-project
      details" message, NOT the technical endpoint-naming prompt.

These tests lock all three layers.
"""

from __future__ import annotations

from pathlib import Path

_AGENT_ROOT = Path(__file__).resolve().parents[1]


# ── (A) _validate_spec_json hard validation ───────────────────────────


def test_validator_rejects_multi_project_empty_contracts():
    """The validator must return False with the canonical error code
    when 2+ distinct edit projects ship with empty contracts."""
    from v2.agents.spec_generator import _validate_spec_json
    spec = {
        "intent": "improve magic block UI",
        "scope_hint": "sprint",
        "todos": [
            {"description": "frontend changes", "edit_project_ids": ["proj_frontend"]},
            {"description": "backend changes", "edit_project_ids": ["proj_backend"]},
        ],
        "contracts": [],
    }
    ok, err = _validate_spec_json(spec, {"proj_frontend", "proj_backend"})
    assert not ok, "validator must reject multi-project + empty contracts"
    assert "multi_project_requires_contracts" in err, (
        f"error must use canonical code 'multi_project_requires_contracts' for "
        f"classifier mapping; got: {err!r}"
    )


def test_validator_accepts_single_project_empty_contracts():
    """Single-project specs have NO cross-todo HTTP boundary; empty
    contracts is fine."""
    from v2.agents.spec_generator import _validate_spec_json
    spec = {
        "intent": "improve magic block UI",
        "scope_hint": "targeted",
        "todos": [
            {"description": "frontend changes", "edit_project_ids": ["proj_frontend"]},
        ],
        "contracts": [],
    }
    ok, _ = _validate_spec_json(spec, {"proj_frontend"})
    assert ok, "single-project + empty contracts must validate cleanly"


def test_validator_accepts_multi_project_with_contracts():
    """Multi-project + non-empty contracts is the healthy case."""
    from v2.agents.spec_generator import _validate_spec_json
    spec = {
        "intent": "build feature X",
        "scope_hint": "sprint",
        "todos": [
            {"description": "be", "edit_project_ids": ["proj_backend"]},
            {"description": "fe", "edit_project_ids": ["proj_frontend"]},
        ],
        "contracts": [{
            "id": "create_thing",
            "transport": "http",
            "endpoint": {"method": "POST", "path": "/v1/things"},
            "producer": {"project_id": "proj_backend", "todo_idx": 0},
            "consumers": [{"project_id": "proj_frontend", "todo_idx": 1}],
        }],
    }
    ok, err = _validate_spec_json(spec, {"proj_backend", "proj_frontend"})
    assert ok, f"validator failed when contracts present: {err}"


def test_validator_treats_legacy_project_ids_field():
    """Older spec shape uses `project_ids` instead of `edit_project_ids`.
    Both must trigger the multi-project check."""
    from v2.agents.spec_generator import _validate_spec_json
    spec = {
        "intent": "x", "scope_hint": "sprint",
        "todos": [
            {"description": "a", "project_ids": ["proj_x"]},
            {"description": "b", "edit_project_ids": ["proj_y"]},
        ],
        "contracts": [],
    }
    ok, err = _validate_spec_json(spec, {"proj_x", "proj_y"})
    assert not ok
    assert "multi_project_requires_contracts" in err


# ── (B) _build_api_boundaries_hint ────────────────────────────────────


def test_api_boundaries_hint_acme_magic_block_reproducer():
    """The 2026-06-06 Acme reproducer: discovery_summary names
    'Backend V1 provides the API' and 'Main App renders'. The hint
    must surface both as producer/consumer candidates."""
    from v2.agents.spec_generator import _build_api_boundaries_hint
    discovery = {
        "discovery_summary": (
            "The Magic Block system spans three projects: the AI "
            "project generates blocks via Bedrock + server-rendered "
            "templates, the Main App renders and edits them, and "
            "Backend V1 provides the API."
        ),
        "discovery_affected_project_ids": [
            "proj_backend_v1", "proj_ai", "proj_main_app",
        ],
    }
    projects = [
        {"id": "proj_backend_v1", "name": "Backend V1"},
        {"id": "proj_ai", "name": "AI Project"},
        {"id": "proj_main_app", "name": "Main App"},
    ]
    hint = _build_api_boundaries_hint(discovery, projects)
    assert hint, "must produce a hint for the Acme reproducer"
    assert "API BOUNDARIES DETECTED" in hint
    assert "CONTRACTS MANDATORY" in hint
    # Producer side names Backend V1 (the API owner).
    assert "Backend V1" in hint
    # Consumer side names Main App (the renderer).
    assert "Main App" in hint
    # Section 14a reference so the model knows where to look.
    assert "14a" in hint


def test_api_boundaries_hint_empty_when_no_discovery():
    """Without discovery data, hint must be empty — the validator at
    (A) is the safety net for the no-context case."""
    from v2.agents.spec_generator import _build_api_boundaries_hint
    assert _build_api_boundaries_hint(None, [{"id": "p", "name": "P"}]) == ""
    assert _build_api_boundaries_hint({}, []) == ""


def test_api_boundaries_hint_empty_when_no_producer_phrase():
    """When discovery summary doesn't name an API provider, hint is
    empty — we'd rather emit nothing than guess."""
    from v2.agents.spec_generator import _build_api_boundaries_hint
    discovery = {
        "discovery_summary": "Two unrelated projects need styling tweaks",
        "discovery_affected_project_ids": ["proj_a", "proj_b"],
    }
    projects = [
        {"id": "proj_a", "name": "Project A"},
        {"id": "proj_b", "name": "Project B"},
    ]
    assert _build_api_boundaries_hint(discovery, projects) == ""


def test_api_boundaries_hint_empty_for_single_project():
    """If discovery only flags one project, there's no cross-project
    boundary to hint at."""
    from v2.agents.spec_generator import _build_api_boundaries_hint
    discovery = {
        "discovery_summary": "Backend V1 provides the API and renders responses",
        "discovery_affected_project_ids": ["proj_backend_v1"],
    }
    projects = [{"id": "proj_backend_v1", "name": "Backend V1"}]
    assert _build_api_boundaries_hint(discovery, projects) == ""


# ── (C) generate_spec wires the chain-walk failure path ──────────────


def test_generate_spec_signature_accepts_discovery_kwarg():
    """generate_spec must accept the new discovery kwarg so the
    orchestrator can pass session.data through. Without this the
    (B) hint never fires in prod."""
    import inspect

    from v2.agents.spec_generator import generate_spec
    sig = inspect.signature(generate_spec)
    assert "discovery" in sig.parameters, (
        "generate_spec missing the `discovery` kwarg — orchestrator "
        "can't surface the API-boundaries hint to spec_gen"
    )


def test_generate_spec_returns_ok_false_on_chain_walk_failure_path():
    """Source-level check — the soft retry's failure branch must set
    ok=False with `multi_project_requires_contracts` so the brain
    walks the chain instead of shipping empty contracts."""
    src = (_AGENT_ROOT / "v2/agents/spec_generator.py").read_text(encoding="utf-8")
    # Both retry-failure branches must set the result not-ok with the
    # canonical error code.
    assert "multi_project_requires_contracts" in src
    # The path must specifically set result["ok"] = False so the
    # orchestrator's chain walks.
    assert 'result["ok"] = False' in src
    # And the corrective re-prompt branch should NOT silently ship
    # empty contracts anymore — the soft path is dead code.
    assert "contracts are advisory" not in src, (
        "old soft-ship path leaked back in — contracts MUST be "
        "enforced via chain-walk, not advisory"
    )


def test_orchestrator_calls_generate_spec_with_discovery():
    """Source-level check — the orchestrator passes session.data's
    discovery_* fields to spec_gen."""
    src = (_AGENT_ROOT / "v2/orchestration/spec_orchestrator.py").read_text(
        encoding="utf-8",
    )
    # The orchestrator must extract discovery_* keys from session.data.
    assert "k.startswith(\"discovery_\")" in src, (
        "orchestrator must extract discovery_* keys from session.data "
        "to pass to generate_spec"
    )
    # And actually pass them as `discovery=` kwarg.
    assert "discovery=_disc_for_gen" in src, (
        "orchestrator must pass discovery= kwarg to generate_spec"
    )


def test_orchestrator_classifies_multi_project_requires_contracts():
    """The new error code must route to needs_clarification, NOT the
    generic error_spec_failed. Customer should see a gentle progress
    message, NOT the technical endpoint prompt."""
    from v2.orchestration.spec_orchestrator import _classify_spec_gen_error
    assert _classify_spec_gen_error(
        "multi_project_requires_contracts"
    ) == "error_spec_needs_clarification"
    assert _classify_spec_gen_error(
        "spec_gen rejected: multi_project_requires_contracts: model "
        "emitted a 3-project spec with empty contracts"
    ) == "error_spec_needs_clarification"
