"""P5: retry feedback must target the root cause (zero-file-change thrash),
not the old generic 'try a different approach' that let the model thrash again."""
from __future__ import annotations

from v2.orchestration.spec_pipeline_v2 import _retry_feedback


def test_attempt_1_has_no_feedback():
    assert _retry_feedback(1, "anything") == ""


def test_zero_file_change_demands_edits_first():
    fb = _retry_feedback(2, "EXECUTOR_ZERO_FILE_CHANGE: plan listed 4 files, wrote 0")
    low = fb.lower()
    assert "edit files" in low and "0 files" in low
    assert "do not re-read" in low or "do not re-search" in low.replace("re-read", "re-search")
    assert "EXECUTOR_ZERO_FILE_CHANGE" in fb  # surfaces the concrete reason


def test_generic_error_gets_change_approach():
    fb = _retry_feedback(3, "build failed: compile error in X.cs")
    assert "change approach" in fb.lower()
    assert "compile error in X.cs" in fb


def test_no_error_is_safe():
    fb = _retry_feedback(2, None)
    assert fb and "no error" in fb.lower()


def test_self_serve_diagnostic_retry_forces_self_investigation():
    fb = _retry_feedback(2, "self_serve_diagnostic: Do backend logs show 'Coach: streaming failed'?")
    low = fb.lower()
    # it must tell the planner to investigate itself, not ask the customer
    assert "yourself" in low
    assert "search_codebase" in low or "read_file" in low
    assert "logs" in low
    # and to only ask for decisions/secrets
    assert "decision" in low or "secret" in low
