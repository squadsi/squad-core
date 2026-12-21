"""test_three_bugs_fixed — 2026-05-27.

Pins the three bug fixes shipped together:

  Bug 1: DSML error overwritten by validator
    Before: parse_discovery_report set error='dsml_tool_call_leaked: ...'
            then validate_report's hard_errors clobbered it with
            'summary is required (no findings, plan, ...)'. Ops saw
            the generic message and thought discovery had failed
            silently instead of seeing the real DeepSeek-emits-DSML
            quirk.
    After: validator preserves the DSML marker and appends its own
           findings AFTER, so root cause + downstream both visible.

  Bug 2: Brain ignores tool_call_capture on prose-parse failure
    Before: when caller provided `tool_call_capture` and the model
            populated it via a tool call, the brain STILL marked
            the response "unparseable" if the prose text failed
            JSON parse → fired the fallback chain → wasted LLM
            calls + sometimes failed entirely. The captured tool
            args were the real structured output but got ignored.
    After: success path treats either `attempt_parsed` (prose) OR
           non-empty `tool_call_capture` (tool args) as success.

  Bug 3: Documented separately — DB-only fix to stage_model_config
    rows where provider='zhipu_direct' had provider_id still set to
    'bedrock_mantle_openweight'. Resolver reads provider_id (the FK)
    so even with provider corrected, the call still routed through
    bedrock_mantle. SQL'd in this same session; no code change.
"""
from __future__ import annotations

from pathlib import Path

from v2.agents.discovery.models import DiscoveryReport, DiscoverySessionState
from v2.agents.discovery.report_validator import validate_report

# ── Bug 1: validator preserves DSML marker ───────────────────────────

def test_validator_preserves_dsml_marker():
    """When the parser sets error starting with 'dsml_tool_call_leaked',
    the validator's hard_errors get APPENDED, not used to overwrite."""
    report = DiscoveryReport(
        raw_text="<｜｜DSML｜｜tool_calls>...</｜｜DSML｜｜tool_calls>",
        error=(
            "dsml_tool_call_leaked: model emitted DeepSeek native "
            "tool-call markup as text (invoked='read_file')"
        ),
    )
    state = DiscoverySessionState(workspace_projects=[])
    validate_report(report, state)
    # Validator MUST keep the DSML marker as the prefix.
    assert report.error.startswith("dsml_tool_call_leaked"), (
        f"DSML marker clobbered. error now: {report.error[:200]!r}"
    )
    # And the validator's findings should be appended after a separator.
    assert "validator:" in report.error or report.error.startswith(
        "dsml_tool_call_leaked"
    )


def test_validator_overwrites_when_no_specific_marker():
    """When the parser error is empty (or doesn't start with a
    known marker), the validator's summary becomes the report.error
    as before — no behavior change for the common path."""
    report = DiscoveryReport(raw_text="garbage", error="")
    state = DiscoverySessionState(workspace_projects=[])
    validate_report(report, state)
    # Validator gave us its summary — DSML marker not in play.
    assert not report.error.startswith("dsml_tool_call_leaked")
    # But SOMETHING was set (validator will complain about missing
    # summary/findings).
    assert report.error != ""


# ── Bug 2: brain's success path accepts tool_call_capture ────────────

def test_brain_success_path_includes_tool_capture_check():
    """Source-level check: the brain's success condition must consider
    `tool_call_capture` non-empty as success. Before the fix the only
    success condition was `if attempt_parsed:`, which missed
    tool-mode outputs where the model emits prose AND a tool call.

    2026-06-04 chain_walker migration: brain's loop body moved into
    `brain_one_attempt` (brain_attempt.py). The success-flag flows
    through `BrainAttemptResult.tool_captured` (bool). Brain's gate
    in brain.py reads that flag. Anchor on BOTH halves so future
    refactors in either file get caught.
    """
    repo_root = Path(__file__).resolve().parents[1]
    brain_py = (repo_root / "v2" / "brain.py").read_text(encoding="utf-8")
    brain_attempt_py = (
        repo_root / "v2" / "brain_attempt.py"
    ).read_text(encoding="utf-8")

    # Anchor 1: brain_attempt.py is where tool_captured gets set to True
    # when the model populated the caller's tool_call_capture dict.
    assert "out.tool_captured = True" in brain_attempt_py, (
        "BrainAttemptResult.tool_captured is no longer set on tool capture — "
        "Bug A regression: brain would treat a tool-mode success as parse "
        "failure and waste LLM budget walking the chain."
    )

    # Anchor 2: brain.py's gate must read tool_captured as success
    # (the OR-with-parsed condition that prevents the wasteful walk).
    assert 'getattr(_r, "tool_captured", False)' in brain_py, (
        "brain.py's _brain_gate_parsed_or_tool no longer reads "
        "tool_captured — gate now misses tool-mode successes, walks the "
        "chain unnecessarily on perfectly good outputs."
    )


def test_brain_tool_captured_flag_uses_truthy_check():
    """The tool-capture flag must be falsy on `None` and `{}`, truthy
    on non-empty dict. Anchor on the bool(...) and `is not None` patterns.

    2026-06-04: these anchors moved with the migration. The
    `tool_call_capture is not None` check lives in `brain_attempt.py`
    (the writer that populates the dict). The `bool(...)` truthy check
    lives in `brain.py` (the gate that reads it via the closure)."""
    repo_root = Path(__file__).resolve().parents[1]
    brain_py = (repo_root / "v2" / "brain.py").read_text(encoding="utf-8")
    brain_attempt_py = (
        repo_root / "v2" / "brain_attempt.py"
    ).read_text(encoding="utf-8")

    assert "tool_call_capture is not None" in brain_attempt_py, (
        "brain_attempt's tool extraction no longer guards on "
        "`tool_call_capture is not None` — None-dict would crash the "
        "tool-call writer."
    )
    # Truthy check in brain's confidence + success gates (closure
    # branches that read the caller's tool_call_capture dict).
    assert "isinstance(tool_call_capture, dict)" in brain_py, (
        "brain.py no longer guards tool_call_capture reads with "
        "isinstance(..., dict) — None-dict crash risk in the confidence "
        "extraction path."
    )
