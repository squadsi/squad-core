"""Repo test conventions + plan-tweak test asks (live pytest #14853 trial, 2026-12-22).

The tests-only-on-request strip removed the testing/typing_checks.py step on every
generation, also after the user asked twice in a plan tweak to put it back. Now test
todos are kept when the repo's own conventions require tests (PR template / CONTRIBUTING,
typing-check suite, tests covering the touched module, public API change) or the user
asks in a plan tweak — and still stripped for repos without a test suite, docs-only
changes and an explicit "no tests".
"""
from __future__ import annotations

import pytest

from v2 import no_tests_guard as ntg
from v2 import repo_test_conventions as rtc
from v2 import test_policy as tp
from v2.agents import spec_generator as sg
from v2.contracts import persist_ids

PYTEST_REQUEST = ("Expose FixtureFunctionDefinition as part of the public API: export it from "
                  "src/pytest/__init__.py, make it Generic and keep mypy passing.")


def _todos():
    return [
        {"title": "Export FixtureFunctionDefinition", "todo_type": "code_change",
         "description": "Edit src/_pytest/fixtures.py and src/pytest/__init__.py (add to __all__)."},
        {"title": "Add assert_type checks in typing_checks.py", "todo_type": "test_update",
         "description": "Extend testing/typing_checks.py with assert_type checks."},
    ]


def _mk(root, files):
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)


@pytest.fixture(autouse=True)
def _clean(monkeypatch, tmp_path):
    rtc._CACHE.clear()
    rtc.set_feedback("")
    monkeypatch.setenv("WORKSPACES_PATH", str(tmp_path / "ws"))
    yield
    rtc.set_feedback("")


def _pytest_like(tmp_path):
    root = tmp_path / "ws" / "proj_py" / "pytest"
    _mk(root, {
        ".github/PULL_REQUEST_TEMPLATE.md": "- [ ] Include new tests or update existing tests when applicable.\n",
        "CONTRIBUTING.rst": "Contribution guide\n",
        "src/_pytest/fixtures.py": "x = 1\n",
        "src/pytest/__init__.py": "",
        "testing/python/fixtures.py": "def test_a(): pass\n",
        "testing/test_mark.py": "def test_b(): pass\n",
        "testing/typing_checks.py": "",
    })
    return [{"id": "proj_py", "name": "pytest", "repos": {"pytest": "pytest-dev/pytest"}}]


def _tiny(tmp_path):
    root = tmp_path / "ws" / "proj_tiny" / "site"
    _mk(root, {"index.js": "console.log(1)\n", "README.md": "hi\n"})
    return [{"id": "proj_tiny", "name": "site", "repos": {"site": "me/site"}}]


# ── repo conventions keep the test step ──────────────────────────────────

def test_scan_and_decide_pytest_like_repo(tmp_path):
    projects = _pytest_like(tmp_path)
    info = rtc.scan_repo(rtc.repo_dirs(projects)[0])
    assert info["has_suite"] and info["typing_suite"] == "testing/typing_checks.py"
    assert "PULL_REQUEST_TEMPLATE.md" in info["doc_rule"]
    dec = rtc.decide(info, ["src/_pytest/fixtures.py"], PYTEST_REQUEST)
    assert dec["required"] is True
    joined = " | ".join(dec["reasons"])
    assert "contributing rule" in joined and "typing-check suite" in joined
    assert "existing tests cover src/_pytest/fixtures.py" in joined    # testing/python/fixtures.py
    assert "public API" in joined


def test_strip_keeps_test_todo_when_repo_requires_tests(tmp_path):
    projects = _pytest_like(tmp_path)
    parsed = {"todos": _todos()}
    assert sg._strip_unsolicited_test_todos(parsed, PYTEST_REQUEST, projects) == 0
    assert [t["todo_type"] for t in parsed["todos"]] == ["code_change", "test_update"]
    pol = parsed["tests_policy"]
    assert pol["required"] is True and pol["source"] == "repo_conventions" and pol["repo"] == "pytest"
    # persisted on the spec analysis → builder + commit guard follow it
    assert persist_ids.analysis_extras(parsed)["tests_policy"] == pol
    assert "REPO TEST CONVENTION" in rtc.prompt_hint(projects, PYTEST_REQUEST)


@pytest.mark.parametrize("files,touched,text,required", [
    # a test suite + a covering test file, plain bug fix → kept (existing tests cover it)
    ({"app/cart.py": "", "tests/test_cart.py": "", "tests/test_x.py": ""}, ["app/cart.py"],
     "fix the cart total rounding", True),
    # a test suite but nothing ties it to the change and no rule → stripped (old policy)
    ({"app/cart.py": "", "tests/test_users.py": "", "tests/test_x.py": ""}, ["app/cart.py"],
     "fix the cart total rounding", False),
    # docs-only change in a repo that requires tests → stripped
    ({"CONTRIBUTING.md": "Please add tests for every change.", "docs/a.md": "",
      "tests/test_a.py": "", "tests/test_b.py": ""}, ["docs/a.md", "README.md"], "fix a typo in the docs", False),
    # no test suite at all → stripped even for a public API change
    ({"lib/index.js": ""}, ["lib/index.js"], "export a new public api function", False),
])
def test_decide_matrix(tmp_path, files, touched, text, required):
    root = tmp_path / "repo"
    _mk(root, files)
    assert rtc.decide(rtc.scan_repo(root), touched, text)["required"] is required


def test_trivial_repo_still_strips(tmp_path):
    projects = _tiny(tmp_path)
    parsed = {"todos": [{"title": "Fix the log line", "todo_type": "code_change", "description": "index.js"},
                        {"title": "Add tests for index", "todo_type": "test_update", "description": "x"}]}
    assert sg._strip_unsolicited_test_todos(parsed, "change the log line in index.js", projects) == 1
    assert [t["todo_type"] for t in parsed["todos"]] == ["code_change"]
    assert "tests_policy" not in parsed and rtc.prompt_hint(projects, "change the log") == ""


def test_user_no_tests_wins_over_repo_conventions(tmp_path):
    projects = _pytest_like(tmp_path)
    parsed = {"todos": _todos()}
    msg = PYTEST_REQUEST + " No tests please."
    assert sg._strip_unsolicited_test_todos(parsed, msg, projects) == 1
    assert "tests_policy" not in parsed and rtc.prompt_hint(projects, msg) == ""


def test_flag_off_restores_old_policy(tmp_path, monkeypatch):
    projects = _pytest_like(tmp_path)
    monkeypatch.setenv("SQ_REPO_TEST_CONVENTIONS", "off")
    parsed = {"todos": _todos()}
    assert sg._strip_unsolicited_test_todos(parsed, PYTEST_REQUEST, projects) == 1


# ── plan tweak (📝): an explicit ask is never stripped ────────────────────

@pytest.mark.parametrize("fb,asked", [
    ("put back the typing_checks step", True),            # names the stripped step
    ("please put back the typing_checks.py step", True),  # names the test file
    ("add tests for the new overloads", True),            # explicit
    ("also cover it with unit tests", True),
    ("keep the test step", True),                         # plain mention
    ("rename the class to FixtureDef", False),
    ("drop the tests, no tests please", False),           # refusal
])
def test_tweak_asks_tests(fb, asked):
    assert rtc.tweak_asks_tests(fb, _todos()) is asked


def test_plan_tweak_keeps_tests_even_without_repo_conventions(tmp_path):
    projects = _tiny(tmp_path)                    # no test suite at all
    rtc.set_feedback("put back the typing_checks step")
    parsed = {"todos": _todos()}
    assert sg._strip_unsolicited_test_todos(parsed, "expose the class", projects) == 0
    assert parsed["tests_policy"]["source"] == "plan_tweak"
    rtc.set_feedback("put back the typing_checks.py test step")
    assert "plan revision" in rtc.prompt_hint(projects, "expose the class")
    # a tweak that says nothing about tests changes nothing
    rtc.set_feedback("rename the class")
    parsed = {"todos": _todos()}
    assert sg._strip_unsolicited_test_todos(parsed, "expose the class", projects) == 1


def test_generate_spec_takes_revision_feedback():
    import inspect
    sig = inspect.signature(sg.generate_spec)
    assert "revision_feedback" in sig.parameters
    from v2.orchestration import spec_orchestrator as so
    assert "revision_feedback=feedback" in inspect.getsource(so)


# ── builder write guard + commit guard follow the stored decision ────────

def test_spec_allows_tests():
    assert tp.spec_allows_tests({"tests_policy": {"required": True}}) is True
    assert tp.spec_allows_tests({"revision_feedback": "add tests for the overloads"}) is True
    assert tp.spec_allows_tests({"revision_feedback": "rename it"}) is False
    assert tp.spec_allows_tests({"tests_policy": {"required": True},
                                 "revision_feedback": "no tests please"}) is False
    assert tp.spec_allows_tests(None) is False


def test_requested_for_spec_and_commit_guard_read_the_policy(monkeypatch):
    import db
    row = {"tenant_id": "t", "user_message": "expose FixtureFunctionDefinition", "initiative_id": None,
           "analysis": {"tests_policy": {"required": True, "source": "repo_conventions"}}}
    monkeypatch.setattr(db, "fetch_one", lambda q, a=None: row)
    assert tp.requested_for_spec("spec_x", "") is True
    d = ntg.decide_for("spec_x", "", where="t")
    assert d["asked"] is True and d["reason"] == "spec_tests_policy"
    # a project brief explicitly marked "tests not requested" keeps its mark
    assert tp.requested_for_spec("spec_x", "brief " + tp.MARK_OFF) is False
    assert ntg.decide_for("spec_x", "brief " + tp.MARK_OFF, where="t")["asked"] is False
    row["analysis"] = {}
    assert tp.requested_for_spec("spec_x", "") is False
    assert ntg.decide_for("spec_x", "", where="t")["asked"] is False
