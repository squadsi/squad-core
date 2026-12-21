"""Regression tests for the 2026-06-10 over-forcing fix batch (audit v3).

Five fixes shipped (F4/F7/F8 deferred — see PROMPT_AUDIT_REPORT.md v3):

  F1 confidence de-coercion — submit_spec no longer threatens the model
     with "values < 0.75 trigger a retry, report >= 0.75"; confidence is
     promoted to required; the capture fallback no longer fabricates an
     inflated 0.85.
  F2 validation truncation — gate-1's classify() call passes an explicit
     max_tokens=1200 so reasoning-model thinking doesn't eat the
     400-token default budget before the JSON (live: content_len=114
     truncated mid-object, chain walked on most validation calls).
  F3 length floors 500→200 — terse-but-correct analyses/plans stop
     being rejected for brevity (anti-padding).
  F5 summary-rescue tier — ≤2 customer_summary violations rewrite JUST
     the summary via the metadata tier instead of chain-walking the
     whole plan; ≥3 still chain-walks.
  F6 glob escape valve — touches_files_glob description tells the model
     to emit ["**/*"] when it hasn't seen the repo layout instead of
     fabricating plausible paths.
"""
from __future__ import annotations

import inspect

# ── F1 — confidence de-coercion ──────────────────────────────────────

def test_submit_spec_confidence_is_required():
    from v2.tool_schemas import SUBMIT_SPEC_TOOL
    req = SUBMIT_SPEC_TOOL["function"]["parameters"]["required"]
    assert "confidence" in req, (
        "confidence dropped from submit_spec required fields — models "
        "will omit it and the fallback default decides the gate instead "
        "of the model's actual estimate."
    )


def test_submit_spec_confidence_description_not_coercive():
    """The description must NOT tell the model how to dodge the
    clarification gate. Pre-fix: 'Values < 0.75 trigger a clarification
    retry, so do NOT default to 0 ... you should report >= 0.75'."""
    from v2.tool_schemas import SUBMIT_SPEC_TOOL
    desc = SUBMIT_SPEC_TOOL["function"]["parameters"]["properties"]["confidence"]["description"]
    assert "do NOT default to 0" not in desc, (
        "Coercive phrasing is back in the confidence description"
    )
    assert "you should report ≥ 0.75" not in desc and "you should report >= 0.75" not in desc, (
        "The description again instructs the model to inflate past the threshold"
    )
    # The de-coerced framing presents the clarification as a good outcome
    assert "GOOD outcome" in desc or "good outcome" in desc.lower(), (
        "Description should frame the clarification question as a good "
        "outcome for ambiguous requests, not a failure to dodge."
    )
    assert "HONEST" in desc.upper(), "Description should ask for an honest estimate"


def test_submit_spec_capture_confidence_not_inflated():
    """Confidence must never be fabricated into an inflated value.

    2026-06-11 (#4): the builder now makes confidence a REQUIRED Pydantic
    field, so there is no omission path to default at all — strictly
    stronger than the old 0.75 floor-fallback. Pin two things:
      1. No fabricated default of ANY value (no `else 0.75` / `else 0.85`
         confidence fallback remains).
      2. The captured value is clamped to [0,1], not invented.
    """
    from v2 import tool_schemas
    src = inspect.getsource(tool_schemas.build_submit_spec_tool)
    assert "else 0.85" not in src, (
        "The fabricated 0.85 confidence default is back — admin "
        "confidence aggregates will read healthier than reality."
    )
    assert "else 0.75" not in src, (
        "A fabricated confidence fallback is back. confidence is now "
        "REQUIRED — there must be no `else <value>` default path."
    )
    # The honest path: clamp what the model sent, never invent.
    assert "min(1.0, float(confidence))" in src, (
        "confidence must be clamped to [0,1] from the model's value, "
        "not fabricated"
    )


# ── F2 — validation token budget ─────────────────────────────────────

def test_gate1_passes_explicit_max_tokens():
    """gate-1 must override BRAIN_MAX_TOKENS (400) — reasoning models on
    validation p1 truncate the JSON inside 400 tokens."""
    from v2 import gates
    src = inspect.getsource(gates.validate_analysis)
    assert "max_tokens=1200" in src, (
        "gate-1 classify() call no longer passes max_tokens=1200 — "
        "DeepSeek-tier validation calls will truncate at the 400-token "
        "brain default and chain-walk on every analysis again."
    )


# ── F3 — length floors ───────────────────────────────────────────────

def test_analysis_min_length_lowered():
    from v2.gates import _ANALYSIS_MIN_LENGTH
    assert _ANALYSIS_MIN_LENGTH == 200, (
        f"_ANALYSIS_MIN_LENGTH is {_ANALYSIS_MIN_LENGTH}, expected 200. "
        "The 500 floor rejected correct terse analyses and trained "
        "models to pad."
    )


def test_planner_gate_too_short_lowered():
    from v2.orchestration import spec_pipeline
    src = inspect.getsource(spec_pipeline._plan_milestone)
    assert "gate_too_short(min_chars=200)" in src, (
        "Planner chain gate_too_short floor is no longer 200"
    )
    assert "gate_too_short(min_chars=500)" not in src, (
        "The old 500-char planner floor is back"
    )


# ── F5 — summary rescue tier ─────────────────────────────────────────

def test_summary_rescue_tier_exists():
    """≤2 violations must attempt an in-place summary rewrite before
    chain-walking the whole plan."""
    from v2.orchestration import spec_pipeline
    src = inspect.getsource(spec_pipeline._plan_milestone)
    assert "len(_customer_summary_bad) <= 2" in src, (
        "The ≤2-violation rescue tier is gone — every near-miss summary "
        "chain-walks the whole plan again (precision punished, "
        "vagueness passes)."
    )
    # The rescue must re-validate the rewrite before accepting it
    idx = src.find("len(_customer_summary_bad) <= 2")
    window = src[idx: idx + 3000]
    assert "find_customer_summary_violations(_rw)" in window, (
        "The rescue tier no longer re-validates the rewritten summary — "
        "a dirty rewrite could ship to the customer."
    )
    # And it must clear the violation list only on success
    assert "_customer_summary_bad = []" in window, (
        "Rescue success no longer clears the violation flag — the plan "
        "would still chain-walk after a successful rewrite."
    )


def test_summary_rescue_keeps_chain_walk_for_changelogs():
    """≥3 violations (a genuine engineering changelog) must still take
    the original chain-walk path — the elif branch stays."""
    from v2.orchestration import spec_pipeline
    src = inspect.getsource(spec_pipeline._plan_milestone)
    assert "customer_summary_engineering_changelog" in src, (
        "The chain-walk fallback for real engineering changelogs was "
        "removed — heavy violations would ship to the customer."
    )


# ── F6 — glob escape valve ───────────────────────────────────────────

def test_spec_generator_glob_escape_valve():
    from v2.agents.spec_generator import _SYSTEM_PROMPT
    assert '["**/*"]' in _SYSTEM_PROMPT, (
        "The touches_files_glob escape valve is gone — the prompt again "
        "forces the model to fabricate plausible-looking globs before "
        "any code was read, and Phase-5 routing consumes the fabrications."
    )
    assert "FABRICATED" in _SYSTEM_PROMPT or "Never invent" in _SYSTEM_PROMPT, (
        "The anti-fabrication framing for globs was dropped"
    )
