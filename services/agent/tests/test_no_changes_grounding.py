"""R1 — a NO_CHANGES_NEEDED claim must be backed by REAL workspace inspection
(>=1 read_file / atlas_* / grep tool call), not by prose that merely mentions
reading. Closes the substring-grounding bypass in validate_execution_result.
"""
from v2.gates import validate_execution_result


def test_no_changes_blocked_without_inspection():
    # Hallucinated "no changes" after an empty/failed clone — 0 inspection calls.
    ok, reason = validate_execution_result(
        [],
        "NO_CHANGES_NEEDED: I read the files and searched; nothing to change.",
        inspect_tool_calls=0,
    )
    assert ok is False
    assert "unsubstantiated" in reason


def test_no_changes_allowed_with_real_inspection():
    ok, reason = validate_execution_result(
        [],
        "NO_CHANGES_NEEDED: the change already lives in the sibling project.",
        inspect_tool_calls=3,
    )
    assert ok is True
    assert reason == "no_changes_needed"


def test_prose_bypass_is_closed_when_count_provided():
    # The exact OLD bypass: long prose that says "read"/"file" but 0 tools ran.
    # Previously PASSED via the >=200-chars / substring heuristic.
    ok, _ = validate_execution_result(
        [],
        "NO_CHANGES_NEEDED: I read the file thoroughly. " + "reasoning " * 40,
        inspect_tool_calls=0,
    )
    assert ok is False


def test_backward_compat_without_count():
    # Callers that don't pass the count keep the legacy (weak) text heuristic.
    ok, _ = validate_execution_result(
        [],
        "NO_CHANGES_NEEDED: I read the files, nothing to do.",
    )
    assert ok is True


def test_real_edits_still_ok():
    ok, reason = validate_execution_result(
        ["src/app.py"], "done", inspect_tool_calls=0,
    )
    assert ok is True
    assert reason == "ok"
