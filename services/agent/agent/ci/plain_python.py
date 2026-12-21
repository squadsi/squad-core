"""agent/ci/plain_python.py — verification for a plain Python repo (no pyproject.toml /
setup.py / requirements.txt / pytest config).

First live PR (2026-12-21, squadsi/sandbox #1): a repo of bare `*.py` files with a root
`test_hello.py` was never verified — ratchet found no build command (it needed a
packaging file) and selftest found no tests (it needed tests/ / pytest.ini / conftest.py),
so the PR could only end `unverified_no_ci`.

Rule (pure, file-based, never raises):
  * build = byte-compile every tracked (and new, not ignored) `*.py` with py_compile
  * tests = `python -m pytest -q` when the repo has `test_*.py` / `*_test.py` files
    anywhere; stdlib `unittest discover` when pytest is not installed.
Only used when no other stack (Node, .NET, Django, packaged Python) was detected.
"""
from __future__ import annotations

import os
import re

from observability.logging import get_logger

_log = get_logger("squad.plain_python")

_SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "env", "__pycache__", "dist",
              "build", ".tox", ".mypy_cache", ".pytest_cache", "site-packages"}
_TEST_FILE = re.compile(r"(test_.+|.+_test)\.py")

BUILD_CMD = ("git ls-files -z -co --exclude-standard -- '*.py' 2>/dev/null"
             " | xargs -0 -r python -m py_compile")


def _walk_py(cwd: str, depth: int = 4):
    root_depth = cwd.rstrip(os.sep).count(os.sep)
    try:
        for dp, dns, fns in os.walk(cwd):
            dns[:] = [d for d in dns if d not in _SKIP_DIRS and not d.startswith(".")]
            if dp.count(os.sep) - root_depth >= depth:
                dns[:] = []
            for f in fns:
                if f.endswith(".py"):
                    yield f
    except OSError as e:
        _log.debug("plain_python.walk_failed", error=type(e).__name__)
        return


def has_python(cwd: str) -> bool:
    """The repo has at least one .py file (outside venvs / vendored dirs)."""
    return next(iter(_walk_py(cwd)), None) is not None


def test_patterns(cwd: str) -> list:
    """unittest discover patterns that match test files in the repo ([] = no tests)."""
    names = [f for f in _walk_py(cwd) if _TEST_FILE.fullmatch(f)]
    out = []
    if any(n.startswith("test_") for n in names):
        out.append("test_*.py")
    if any(n.endswith("_test.py") and not n.startswith("test_") for n in names):
        out.append("*_test.py")
    return out


def test_command(cwd: str) -> str:
    """pytest when installed, else unittest discover; '' when the repo has no test files."""
    pats = test_patterns(cwd)
    if not pats:
        return ""
    fallback = " && ".join(f"python -m unittest discover -q -p '{p}'" for p in pats)
    return ("if python -c 'import pytest' >/dev/null 2>&1; "
            f"then python -m pytest -q; else {fallback}; fi")


_OTHER_STACKS = ("go.mod", "Cargo.toml", "pom.xml", "build.gradle", "build.gradle.kts",
                 "Gemfile", "composer.json", "mix.exs", "package.json", "manage.py")


def detect(cwd: str) -> dict:
    """{"build_cmd", "test_cmd", "framework"} for a plain Python repo; {} when not Python
    or when the root belongs to another stack (Go, Rust, Java, Ruby, PHP, Elixir, Node)."""
    if any(os.path.exists(os.path.join(cwd, m)) for m in _OTHER_STACKS):
        return {}
    if not has_python(cwd):
        return {}
    return {"framework": "python", "build_cmd": BUILD_CMD, "test_cmd": test_command(cwd)}


__all__ = ["BUILD_CMD", "has_python", "test_patterns", "test_command", "detect"]
