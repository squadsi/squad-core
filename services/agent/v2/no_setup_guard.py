"""v2/no_setup_guard.py — Squad never adds setup / config files the request did not need.

Live run #2 (squadsi/sandbox#2, 2026-12-21): «Add a hello.py script … with a unit test and a short README section» got
a 4th plan step «Add Python test-running setup and dependency manifest» → `pytest.ini` + `requirements-dev.txt` in
the PR. A stdlib `unittest` test needs neither, and Squad's own verification runs plain Python tests as they are
(agent/ci/plain_python: py_compile + pytest when installed, else `unittest discover`).

Rules (all tenants; no flag — an unrequested config file is never right):
  * spec_strip() — at planning, a todo whose deliverable is only test / tooling setup, a config file or a dependency
    manifest («Add Python test-running setup and dependency manifest», «Configure pytest») is dropped unless the
    user's own words ask for setup / config / dependencies / tooling / CI or name such a file;
  * commit_step() — right before a step's commit, a NEW tooling config file (pytest.ini, tox.ini, setup.cfg, mypy.ini,
    .flake8, .pylintrc, ruff.toml, .editorconfig, .pre-commit-config.yaml) or a NEW requirements*.txt that lists only
    test / lint tools is taken out of the commit, under the same «unless asked» rule. Product files and a
    requirements.txt with real runtime packages are never touched.
PURE except commit_step (git in the step's checkout); never raises.
"""
from __future__ import annotations

import os
import re
from typing import Callable, Iterable, Optional

from observability.logging import get_logger

log = get_logger("squad.no_setup_guard")

CONFIG_FILES = frozenset({"pytest.ini", "tox.ini", "setup.cfg", "mypy.ini", ".flake8", ".pylintrc", "ruff.toml",
                          ".ruff.toml", ".editorconfig", ".pre-commit-config.yaml", ".coveragerc"})
_REQ_FILE = re.compile(r"(?:^|/)(?:dev-|test-)?requirements(?:[-_.](?:dev|test|tests|ci|lint))?\.txt$", re.I)
_TOOL_PKGS = re.compile(r"^(?:pytest(?:-[\w-]+)?|coverage|flake8|black|ruff|mypy|pylint|tox|isort|pre-commit|"
                        r"nose2?|hypothesis|mock|unittest2)\b", re.I)
# the user's own words ask for setup (or name the file)
_ASK = re.compile(r"\b(?:set ?up|setup|config(?:ure|uration)?|tooling|dependenc(?:y|ies)|requirements(?:\.txt)?|"
                  r"manifest|pytest\.ini|tox|pyproject|setup\.cfg|lint(?:er|ing)?|ci|pipeline|workflow|"
                  r"install(?:able|ation)?|packag(?:e|ing))\b", re.I)
# a todo whose deliverable is only setup
_SETUP_TITLE = re.compile(r"\b(?:set ?up|setup|config(?:ure|uration)?|tooling|dependenc(?:y|ies)|requirements|"
                          r"manifest|test[- ]running|test runner|pytest\.ini|tox|linter|lint)\b", re.I)
_PRODUCT = re.compile(r"\b(?:endpoint|page|screen|api|webhook|route|button|form|feature|model|table|migration|"
                      r"payment|login|auth|email|integration|script|function|command|cli|service|component)\b", re.I)


def asked(texts: Iterable[str]) -> bool:
    """PURE. The user's own words ask for setup / config / dependencies (or name such a file)."""
    return any(_ASK.search(str(t or "")) for t in texts or [])


def setup_only(title: str, todo_type: str = "") -> bool:
    """PURE. The todo's deliverable is test / tooling setup, a config file or a dependency manifest — nothing the
    product does («Add Python test-running setup and dependency manifest»)."""
    t = str(title or "")
    if not _SETUP_TITLE.search(t):
        return False
    return not _PRODUCT.search(_SETUP_TITLE.sub(" ", t))


def spec_strip(kept: list, kept_old: list, user_message: str, get: Optional[Callable] = None) -> tuple:
    """spec_generator._strip_unsolicited_test_todos: (kept, kept_old, n stripped) without the unrequested
    setup-only todos. Never raises."""
    try:
        if asked([user_message]):
            return kept, kept_old, 0
        g = get or (lambda t, k: (t or {}).get(k))
        k2, i2, gone = [], [], []
        for t, i in zip(kept, kept_old):
            if isinstance(t, dict) and setup_only(str(g(t, "title") or ""), str(g(t, "todo_type") or "")):
                gone.append(str(g(t, "title") or "")[:80])
                continue
            k2.append(t)
            i2.append(i)
        if not gone or not k2:          # never strip the whole plan
            return kept, kept_old, 0
        log.warning("no_setup_spec_stripped", titles=gone[:10])
        return k2, i2, len(gone)
    except Exception as e:  # noqa: BLE001 — never break spec generation
        log.warning("no_setup_spec_strip_failed", error=str(e)[:200])
        return kept, kept_old, 0


def _tool_only_requirements(text: str) -> bool:
    lines = [ln.split("#", 1)[0].strip() for ln in str(text or "").splitlines()]
    pkgs = [ln for ln in lines if ln and not ln.startswith("-")]
    return bool(pkgs) and all(_TOOL_PKGS.match(p) for p in pkgs)


def commit_drops(name_status: str, read: Callable[[str], str]) -> list:
    """PURE. The NEW config / tool-only requirements files of a step's staged changes ([path])."""
    out = []
    for ln in str(name_status or "").splitlines():
        parts = ln.split("\t")
        if len(parts) < 2 or not parts[0].startswith("A"):
            continue
        path = parts[-1].strip()
        base = os.path.basename(path)
        if base in CONFIG_FILES or (_REQ_FILE.search(path) and _tool_only_requirements(read(path))):
            out.append(path)
    return out


def commit_step(tmpdir: str, run: Callable, texts: Iterable[str]) -> list:
    """Right before 'git commit': take the unrequested NEW config files out of the step's commit (and the checkout).
    Returns the dropped paths. Never raises."""
    try:
        if asked(texts):
            return []
        ns = run(["git", "diff", "--cached", "--name-status"], cwd=tmpdir, deadline_seconds=60)

        def _read(p: str) -> str:
            full = os.path.realpath(os.path.join(tmpdir, p))
            if not full.startswith(os.path.realpath(tmpdir) + os.sep) or not os.path.isfile(full):
                return ""
            with open(full, encoding="utf-8", errors="replace") as fh:
                return fh.read(20_000)

        drops = commit_drops(getattr(ns, "stdout", "") or "", _read)
        for p in drops:
            run(["git", "rm", "-q", "-f", "--cached", "--ignore-unmatch", "--", p], cwd=tmpdir, deadline_seconds=60)
            full = os.path.realpath(os.path.join(tmpdir, p))
            if full.startswith(os.path.realpath(tmpdir) + os.sep) and os.path.isfile(full):
                os.remove(full)
        if drops:
            log.warning("no_setup_guard_dropped", paths=drops[:20])
        return drops
    except Exception as e:  # noqa: BLE001 — never break a commit on the guard
        log.warning("no_setup_guard_failed", error=str(e)[:300])
        return []


__all__ = ["CONFIG_FILES", "asked", "commit_drops", "commit_step", "setup_only", "spec_strip"]
