"""test_template_context_rules — 2026-05-27.

Pins the framework-template-context restrictions added to the
executor system prompt after the Acme Main App PR shipped
broken Angular template code:

  {{ Array.isArray(qa.answer) ? qa.answer.join('، ') : qa.answer }}
  → TS2339: Property 'Array' does not exist on type 'LeadDetailComponent'

In Angular templates, JavaScript globals (`Array`, `Math`, `JSON`,
`Object`, `parseInt`, etc.) are NOT directly accessible. The executor
LLM treated the template as raw TypeScript, which it isn't.

The fix is prompt-level: add explicit framework-by-framework rules
to `unified.SYSTEM_PROMPT` so the LLM knows the restriction before
emitting any template code. Source-level tests so a future
'simplification' of the prompt can't silently drop the rule.
"""
from __future__ import annotations

from pathlib import Path

UNIFIED = (
    Path(__file__).resolve().parents[1] / "v2" / "agents" / "unified.py"
)


def _src() -> str:
    return UNIFIED.read_text(encoding="utf-8")


def test_template_context_section_exists():
    """The dedicated section must exist with a clear heading so the
    LLM tokenizes it as a distinct rule rather than blending with
    surrounding text."""
    src = _src()
    assert "Template-context restrictions" in src, (
        "template-context restrictions section missing from executor prompt"
    )


def test_angular_globals_forbidden_with_concrete_examples():
    """The Angular section must call out the specific JS globals that
    do NOT work in Angular templates, with the exact compile-error
    pattern. Concrete BAD/GOOD examples beat abstract rules for LLM
    behavior."""
    src = _src()
    # The forbidden tokens by name.
    assert "Array.isArray" in src
    assert "Math.max" in src
    assert "JSON.stringify" in src
    assert "parseInt" in src
    # The exact compile error pattern the LLM should pattern-match against.
    assert "does not exist on type 'ComponentName'" in src or (
        "Property 'X' does not exist on type" in src
    )
    # Reference the specific incident error code.
    assert "TS2339" in src


def test_three_correct_fixes_documented():
    """The three correct fixes must be enumerated so the LLM can pick
    the right one. Order matters — pre-compute in component is
    cleanest and listed first."""
    src = _src()
    # Anchor on the literal numbered list.
    assert "Pre-compute in the component" in src
    assert "Expose the global as a class field" in src
    assert "Use a pipe" in src
    # The exact recovery example from the incident — the LLM should
    # see a concrete template→component-method translation.
    assert "getAnswerText" in src
    assert "Array.isArray(qa.answer)" in src
    assert "qa.answer.join" in src


def test_per_framework_breakdown_present():
    """All four major frontend frameworks must be addressed so the
    LLM knows the rule is framework-specific (not 'all templates
    forbid globals') and doesn't over-apply it to React/JSX."""
    src = _src()
    # The four named frameworks.
    assert "**Angular**" in src
    assert "**React/JSX**" in src
    assert "**Vue 3**" in src
    assert "**Svelte**" in src
    # And the distinction that React/Svelte DO allow globals.
    assert "JSX expressions ARE plain JavaScript" in src
    assert "Svelte" in src


def test_incident_failure_shape_documented():
    """The exact failure-mode block from 2026-05-27 must be in the
    prompt so the model can pattern-match against it. LLMs respond
    much better to 'here's exactly what NOT to do' than to abstract
    rules."""
    src = _src()
    # The exact bad code that shipped.
    assert (
        "Array.isArray(qa.answer) ? qa.answer.join('، ') : qa.answer" in src
    )
    # The exact compile errors.
    assert "Property 'Array' does not exist on type 'LeadDetailComponent'" in src
