"""
test_executor.py — Tests for executor logic (without GitHub API)
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from approval.executor import _apply_edit

# ── _apply_edit ──────────────────────────────────────────────────────

def test_apply_edit_basic():
    original = "hello world\nfoo bar\n"
    result = _apply_edit(original, "hello world", "hello WORLD")
    assert result == "hello WORLD\nfoo bar\n"


def test_apply_edit_not_found():
    original = "hello world"
    result = _apply_edit(original, "nonexistent text", "replacement")
    assert result is None


def test_apply_edit_empty_old_content_rejected():
    """Empty old_content = reject (protection from file deletion)"""
    original = "hello world"
    assert _apply_edit(original, "", "new content") is None
    assert _apply_edit(original, "   ", "new content") is None


def test_apply_edit_crlf_normalization():
    """Works even if line endings are different"""
    original = "line1\r\nline2\r\nline3"
    old      = "line1\nline2"          # LF
    result   = _apply_edit(original, old, "REPLACED")
    assert result is not None
    assert "REPLACED" in result


def test_apply_edit_replaces_first_occurrence_only():
    original = "foo foo foo"
    result = _apply_edit(original, "foo", "bar")
    assert result == "bar foo foo"  # First only


def test_apply_edit_multiline():
    original = "a = 1\nb = 2\nc = 3\n"
    old      = "b = 2\n"
    new      = "b = 99\n"
    result   = _apply_edit(original, old, new)
    assert result == "a = 1\nb = 99\nc = 3\n"


# ── changes_json validation ──────────────────────────────────────────

def test_execute_missing_payload():
    from approval.executor import execute_approved_action
    result = execute_approved_action({"payload": {}, "action": "test"})
    assert result["ok"] is False
    assert "data" in result["message"].lower() or "payload" in result["message"].lower()


def test_execute_invalid_json():
    from approval.executor import execute_approved_action
    result = execute_approved_action({
        "payload": {"changes_json": "NOT_VALID_JSON"},
        "action": "test"
    })
    assert result["ok"] is False


def test_execute_missing_repo():
    import json

    from approval.executor import execute_approved_action
    result = execute_approved_action({
        "payload": {"changes_json": json.dumps({"branch_name": "fix/test", "files": []})},
        "action": "test",
        "project_id": "example",
        "id": "test123"
    })
    assert result["ok"] is False
    assert "repo" in result["message"]
