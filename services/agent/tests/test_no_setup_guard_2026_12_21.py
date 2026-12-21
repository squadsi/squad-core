"""v2/no_setup_guard — no unrequested setup / config files (live run #2: pytest.ini + requirements-dev.txt for a
stdlib unittest)."""
import subprocess

from v2 import no_setup_guard as g
from v2.agents import spec_generator as sg

REQ = "Repos: sandbox\n\nAdd a hello.py script that prints Hello from squad-core with a unit test and a short README section"


def test_setup_only_titles():
    assert g.setup_only("Add Python test-running setup and dependency manifest")
    assert g.setup_only("Configure pytest for the repository")
    assert not g.setup_only("Add hello.py script printing Hello from squad-core")
    assert not g.setup_only("Set up the Stripe webhook endpoint")
    assert not g.setup_only("Add unit test covering the hello script output")


def test_asked():
    assert not g.asked([REQ])
    assert g.asked(["Add a pytest.ini and a requirements-dev.txt"])
    assert g.asked(["set up CI for the repo"])


def _spec():
    return {"todos": [
        {"title": "Add hello.py script printing Hello from squad-core", "todo_type": "code_change"},
        {"title": "Add Python test-running setup and dependency manifest", "todo_type": "config_change"},
        {"title": "Add unit test covering the hello script output", "todo_type": "test_update"},
        {"title": "Document the hello script and its test in README", "todo_type": "code_change"},
    ]}


def test_spec_strip_drops_setup_step_even_when_tests_asked():
    parsed = _spec()
    n = sg._strip_unsolicited_test_todos(parsed, REQ, [])
    titles = [t["title"] for t in parsed["todos"]]
    assert n == 1 and len(titles) == 3
    assert "Add Python test-running setup and dependency manifest" not in titles
    assert "Add unit test covering the hello script output" in titles


def test_spec_strip_keeps_setup_when_asked():
    parsed = _spec()
    sg._strip_unsolicited_test_todos(parsed, REQ + " and set up pytest config", [])
    assert len(parsed["todos"]) == 4


def test_spec_strip_never_empties_plan():
    kept, old, n = g.spec_strip([{"title": "Configure pytest"}], [0], "make it nicer")
    assert n == 0 and len(kept) == 1


def test_commit_drops():
    ns = "A\tpytest.ini\nA\trequirements-dev.txt\nA\trequirements.txt\nA\thello.py\nM\tsetup.cfg\n"
    files = {"requirements-dev.txt": "pytest>=7\n", "requirements.txt": "requests==2.31\n"}
    assert g.commit_drops(ns, lambda p: files.get(p, "")) == ["pytest.ini", "requirements-dev.txt"]


def _run(argv, cwd=None, deadline_seconds=60):
    return subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=deadline_seconds)


def test_commit_step_removes_new_config_files(tmp_path):
    d = str(tmp_path)
    _run(["git", "init", "-q", d])
    for name, body in (("hello.py", "print('hi')\n"), ("test_hello.py", "import unittest\n"),
                       ("pytest.ini", "[pytest]\n"), ("requirements-dev.txt", "pytest\n")):
        (tmp_path / name).write_text(body)
    _run(["git", "add", "-A"], cwd=d)
    dropped = g.commit_step(d, _run, [REQ])
    assert sorted(dropped) == ["pytest.ini", "requirements-dev.txt"]
    staged = _run(["git", "diff", "--cached", "--name-only"], cwd=d).stdout.split()
    assert sorted(staged) == ["hello.py", "test_hello.py"]
    assert not (tmp_path / "pytest.ini").exists()


def test_commit_step_keeps_when_asked(tmp_path):
    d = str(tmp_path)
    _run(["git", "init", "-q", d])
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    _run(["git", "add", "-A"], cwd=d)
    assert g.commit_step(d, _run, ["add a pytest.ini config"]) == []


def test_prompt_rule_present():
    assert "no setup / config / tooling / dependency-manifest todo" in sg._SYSTEM_PROMPT
