"""test_summary_scrub — deterministic customer_summary scrub (never-block fix)."""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit

from v2.summary_scrub import scrub_summary_tokens  # noqa: E402


def test_strips_the_live_incident_token():
    # spec_8f028efc: a db_table_name in the summary
    s = "أضفنا الدورات إلى جدول MAS_TRA_Courses ليظهروا في البطاقة."
    out = scrub_summary_tokens(s, [("db_table_name", "MAS_TRA_Courses")])
    assert "MAS_TRA_Courses" not in out
    assert "the relevant data" in out


def test_replaces_by_label_phrase():
    out = scrub_summary_tokens("touch src/app/x.ts and run dotnet build", [
        ("file_path", "src/app/x.ts"), ("sdk_cli_command", "dotnet build")])
    assert "src/app/x.ts" not in out and "dotnet build" not in out


def test_unknown_label_uses_default_phrase():
    out = scrub_summary_tokens("the FOO thing", [("weird_label", "FOO")])
    assert out == "the the relevant part thing"


def test_empty_inputs_safe():
    assert scrub_summary_tokens("", []) == ""
    assert scrub_summary_tokens(None, None) == ""  # type: ignore[arg-type]
    assert scrub_summary_tokens("clean summary", []) == "clean summary"


def test_malformed_violation_skipped():
    assert scrub_summary_tokens("keep me", [None, ("db_table_name",)]) == "keep me"
