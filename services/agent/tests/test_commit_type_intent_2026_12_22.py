"""Commit type follows the todo's intent on every commit path (live pytest #14853 trial,
2026-12-22): all four commits of a new public API were 'fix(squad): …' — the pipeline set
commit_type='fix' whenever the substring 'fix' appeared in the title ('FixtureFunctionDefinition',
'fixture()')."""
from __future__ import annotations

import inspect

import pytest

import branding
from pr_lifecycle import commits

TRIAL_TITLES = [
    ("Make FixtureFunctionDefinition final and generic in its return type", "feat"),
    ("Add typing overloads to the fixture() decorator", "feat"),
    ("Add FixtureFunctionDefinition autoclass to API reference and drop nitpick ignore", "docs"),
    ("Add changelog fragment for public generic FixtureFunctionDefinition", "docs"),
]


@pytest.mark.parametrize("title,want", TRIAL_TITLES)
def test_trial_titles_get_their_intent_type(title, want):
    ms = {"title": title, "todo_type": "code_change"}
    assert branding.commit_subject(title, branding.todo_commit_type(ms)).startswith(f"{want}(squad): ")


@pytest.mark.parametrize("todo,want", [
    ({"todo_type": "test_update", "title": "Add assert_type checks in typing_checks.py"}, "test"),
    ({"data": {"todo_type": "verification"}}, "test"),
    ({"todo_type": "docs"}, "docs"),
    ({"todo_type": "setup"}, "chore"),
    ({"kind": "bug", "title": "Checkout total rounds wrong"}, "fix"),
    ({"kind": "bug", "todo_type": "test_update"}, "test"),     # the todo's own intent wins
    ({"todo_type": "code_change", "title": "Fixture factory"}, ""),   # the title decides
    ({}, ""),
    (None, ""),
])
def test_todo_commit_type(todo, want):
    assert branding.todo_commit_type(todo) == want


def test_fix_only_for_real_fixes():
    assert branding.commit_type("Fix the checkout total rounding") == "fix"
    assert branding.commit_type("Expose FixtureFunctionDefinition as public API") == "feat"
    assert branding.commit_type("Add fixture() overloads", "") == "feat"


def test_pipeline_pr_meta_uses_intent_not_substring():
    from v2.orchestration import spec_pipeline as sp
    src = inspect.getsource(sp._build_pr_meta_for_milestone)
    assert "_commit_type_for(ms)" in src      # run 2: + the todo row's type / files (sp._commit_type_for)
    assert "todo_commit_type(ms)" in inspect.getsource(sp._commit_type_for)
    assert '"fix" in (ms.get("title")' not in src


def test_lifecycle_commit_message_path():
    # claude_runner passes pr_meta commit_type or "feat"; '' / 'feat' let the title decide
    msg = commits.build_commit_message(title="Add typing overloads to the fixture() decorator",
                                       commit_type="feat", spec_id="spec_1")
    assert msg.splitlines()[0].startswith("feat(squad): ")
    msg = commits.build_commit_message(title="Add assert_type checks", commit_type="test", spec_id="spec_1")
    assert msg.splitlines()[0].startswith("test(squad): ")
