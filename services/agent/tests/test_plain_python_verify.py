"""Plain Python repos are verified (first live PR, 2026-12-21): bare *.py + root test_*.py."""
import os
import subprocess

import pytest

from agent.ci import plain_python, ratchet, selftest
from v2 import per_todo_test


def _repo(tmp_path, files):
    for name, body in files.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    return str(tmp_path)


HELLO = "def greet():\n    return 'Hello from squad-core'\n"
TEST = ("import unittest\nimport hello\n\n\nclass T(unittest.TestCase):\n"
        "    def test_greet(self):\n        self.assertEqual(hello.greet(), 'Hello from squad-core')\n")


def test_ratchet_detects_plain_python(tmp_path):
    cwd = _repo(tmp_path, {"hello.py": HELLO, "test_hello.py": TEST})
    d = ratchet.detect_test_command(cwd, {})
    assert d["framework"] == "python"
    assert d["build_cmd"] == plain_python.BUILD_CMD
    assert "python -m pytest -q" in d["test_cmd"]
    assert "unittest discover -q -p 'test_*.py'" in d["test_cmd"]


def test_selftest_runs_root_tests_without_config(tmp_path):
    cwd = _repo(tmp_path, {"hello.py": HELLO, "test_hello.py": TEST})
    assert selftest.test_commands(cwd) == [plain_python.test_command(cwd)]


def test_suffix_test_pattern(tmp_path):
    cwd = _repo(tmp_path, {"pkg/hello.py": HELLO, "pkg/hello_test.py": TEST})
    assert plain_python.test_patterns(cwd) == ["*_test.py"]


def test_no_tests_means_build_only(tmp_path):
    cwd = _repo(tmp_path, {"hello.py": HELLO})
    d = ratchet.detect_test_command(cwd, {})
    assert d["build_cmd"] == plain_python.BUILD_CMD and d["test_cmd"] == ""
    assert selftest.test_commands(cwd) == []


def test_per_todo_gate_uses_plain_command(tmp_path):
    cwd = _repo(tmp_path, {"hello.py": HELLO, "test_hello.py": TEST})
    c = per_todo_test.detect_test_command(cwd)
    assert not c.skip_reason and "pytest" in c.command


@pytest.mark.parametrize("marker", ["go.mod", "Cargo.toml", "package.json", "manage.py"])
def test_other_stacks_unchanged(tmp_path, marker):
    cwd = _repo(tmp_path, {"tool.py": HELLO, "test_tool.py": TEST, marker: "{}"})
    assert plain_python.detect(cwd) == {}


def test_venv_files_ignored(tmp_path):
    cwd = _repo(tmp_path, {".venv/lib/x.py": HELLO, "README.md": "x"})
    assert plain_python.detect(cwd) == {}
    assert ratchet.detect_test_command(cwd, {})["build_cmd"] == ""


def _sh(cmd, cwd):
    # `python` = the interpreter running the tests (the builder image has `python`)
    import sys
    env = dict(os.environ, PATH=os.path.dirname(sys.executable) + os.pathsep + os.environ.get("PATH", ""))
    shim = os.path.join(cwd, ".shim")
    os.makedirs(shim, exist_ok=True)
    if not os.path.exists(os.path.join(shim, "python")):
        os.symlink(sys.executable, os.path.join(shim, "python"))
    env["PATH"] = shim + os.pathsep + env["PATH"]
    return subprocess.run(["bash", "-c", cmd], cwd=cwd, capture_output=True, text=True,
                          env=env, timeout=120)


def test_commands_really_run(tmp_path):
    cwd = _repo(tmp_path, {"hello.py": HELLO, "test_hello.py": TEST})
    assert _sh(plain_python.BUILD_CMD, cwd).returncode == 0
    assert _sh(plain_python.test_command(cwd), cwd).returncode == 0


def test_build_catches_syntax_error(tmp_path):
    cwd = _repo(tmp_path, {"hello.py": "def broken(:\n"})
    assert _sh(plain_python.BUILD_CMD, cwd).returncode != 0


def test_unittest_fallback_red_is_red(tmp_path):
    bad = TEST.replace("'Hello from squad-core')", "'nope')")
    cwd = _repo(tmp_path, {"hello.py": HELLO, "test_hello.py": bad})
    pats = plain_python.test_patterns(cwd)
    cmd = " && ".join(f"python -m unittest discover -q -p '{p}'" for p in pats)
    assert _sh(cmd, cwd).returncode != 0
    assert _sh(plain_python.test_command(cwd), cwd).returncode != 0
