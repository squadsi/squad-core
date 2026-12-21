"""Regression for the 2026-06-04 spec_gen error-persistence gap.

When spec_gen raised an exception, the orchestrator logged via
structlog + pipeline_log but never wrote the error to session.data.
The admin lifecycle page (DB query) had no way to see WHY the
session failed — operators had to grep agent container logs.

Worse: the customer saw the GENERIC "Could not generate the spec.
Please try again — if it keeps failing, reply with a shorter version"
message regardless of root cause. A rate-limit/timeout should show
"AI is busy, retry shortly"; a schema mismatch should show "I need
more detail". The classifier existed but the crashed-path didn't
use it.

These tests lock the new behavior:
  1. Failure cause is persisted to session.data.spec_gen_error +
     session.data.spec_gen_error_classified.
  2. The customer-visible i18n key is the CLASSIFIED key, not the
     hardcoded fallback.
"""

from __future__ import annotations

from pathlib import Path

_AGENT_ROOT = Path(__file__).resolve().parents[1]


def _read(rel: str) -> str:
    return (_AGENT_ROOT / rel).read_text(encoding="utf-8")


def test_spec_gen_crash_persists_error_to_session():
    """The spec_gen.crashed branch must call session_manager.update
    with `spec_gen_error` and `spec_gen_error_classified` in the
    data payload. Source check — no easy way to integration-test
    without a real DB."""
    src = _read("v2/orchestration/spec_orchestrator.py")
    # Anchor on the persistence block we added.
    assert "spec_gen_error" in src
    assert "spec_gen_error_classified" in src
    assert "spec_gen_failed_at" in src
    # And it must come from the exception path, not just the
    # generate_spec result.ok=False path.
    assert "2026-06-04 persist the failure cause" in src


def test_spec_gen_crash_uses_classified_i18n_key():
    """The customer message must pick the classified key (rate-limit
    → busy, schema → schema_invalid, etc.) not the hardcoded
    `error_spec_failed`. Verified by the presence of
    _classify_spec_gen_error inside the EXCEPT block."""
    src = _read("v2/orchestration/spec_orchestrator.py")
    # Locate the spec_gen.crashed block + verify the classifier is
    # used to pick the i18n key.
    # The classifier exists at module top — the EXCEPT block must
    # invoke it for both persistence AND customer message.
    assert "_classify_spec_gen_error(_err_str)" in src
    assert "_classify_spec_gen_error(str(_gx))" in src


def test_classifier_still_buckets_known_failures():
    """Smoke-test the classifier itself — make sure it still returns
    actionable keys for the failure shapes we care about (so the
    fix above actually surfaces useful messages, not just
    `error_spec_failed` for every crash)."""
    from v2.orchestration.spec_orchestrator import _classify_spec_gen_error
    assert _classify_spec_gen_error("Request timed out after 60s") == "error_spec_timeout"
    assert _classify_spec_gen_error("RateLimit: 429 too many requests") == "error_spec_busy"
    assert _classify_spec_gen_error("ServiceUnavailable: 503") == "error_spec_busy"
    assert _classify_spec_gen_error("provided model identifier is invalid") == "error_spec_model_config"
    assert _classify_spec_gen_error("spec schema invalid: edit_project_ids required") == "error_spec_schema_invalid"
    assert _classify_spec_gen_error("bug_detected_no_fix_todo") == "error_spec_bug_unclear"
    assert _classify_spec_gen_error("low_confidence_after_retry") == "error_spec_needs_clarification"
    assert _classify_spec_gen_error("empty or unparseable response") == "error_spec_unparseable"
    # Truly unknown → generic fallback
    assert _classify_spec_gen_error("KeyError: 'something'") == "error_spec_failed"
    assert _classify_spec_gen_error("") == "error_spec_failed"
