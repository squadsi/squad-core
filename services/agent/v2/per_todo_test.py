"""v2/per_todo_test.py — behavioral TEST gate (A+ plan P1), shipped DARK.

The single biggest output-quality lever Squad is missing: running the
project's own test suite against the diff BEFORE the PR is opened. Today
the pipeline compiles/typechecks (per_todo_validate L1) but never runs
tests (`gradle build -x test`; "tests are CI's job").

This module DETECTS the right test command per stack. It is intentionally
SHIPPED DARK behind `SQ_TEST_GATE_MODE` (default "off") and is wired
NOWHERE yet — because the sibling per-todo validation subsystem froze 18
specs on 2026-05-18 when an unproven step was added to the live execution
path. So the gate must be enabled per-tenant and watched before it ever
runs, let alone blocks.

Rollout contract:
  off    (default) — never runs. Pure dead code until explicitly enabled.
  shadow           — runs the test command, LOGS pass/fail, never blocks.
  strict           — a red suite blocks the PR (only after shadow proves
                     a low false-block rate on a canary tenant).

Detection is pure + filesystem-only (no network, no execution), so it is
unit-testable without a builder. Actually RUNNING the command is a
separate, deliberate wiring step gated on the mode being != "off".
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Optional


def test_gate_mode() -> str:
    """'off' (default) | 'shadow' | 'strict'. DARK by default — see the
    2026-05-18 freeze incident in the module docstring."""
    raw = (os.getenv("SQ_TEST_GATE_MODE", "off") or "off").strip().lower()
    return raw if raw in ("shadow", "strict") else "off"


@dataclass
class TestCommand:
    stack: str           # node | python | go | dotnet
    command: str         # shell command to run in the builder sandbox
    skip_reason: str = ""  # non-empty → caller skips, treats as ok
    description: str = ""


def _exists(cwd: str, *parts: str) -> bool:
    return os.path.exists(os.path.join(cwd, *parts))


def _node_has_real_test_script(cwd: str) -> bool:
    """package.json has a `test` script that isn't the npm placeholder
    (`echo "Error: no test specified" && exit 1`)."""
    try:
        with open(os.path.join(cwd, "package.json"), encoding="utf-8") as f:
            pkg = json.load(f)
    except (OSError, ValueError):
        return False
    script = ((pkg.get("scripts") or {}).get("test") or "").strip().lower()
    if not script:
        return False
    return "no test specified" not in script


def detect_test_command(cwd: str) -> TestCommand:
    """Pick the project's test command, or a skip_reason when none / the
    prerequisites aren't met. Skip-safe: NEVER guesses a command that
    can't run — a wrong test command is worse than no gate (it would
    fail-red on every todo and, in strict mode, block every PR)."""
    # Node / TS — only when a real `test` script exists AND deps installed.
    if _exists(cwd, "package.json"):
        if not _exists(cwd, "node_modules"):
            return TestCommand("node", "", skip_reason="no_node_modules")
        if not _node_has_real_test_script(cwd):
            return TestCommand("node", "", skip_reason="no_test_script")
        return TestCommand(
            "node", "npm test --silent",
            description="npm test (package.json test script)",
        )

    # Python — pytest when a test dir / pytest config is present.
    if (_exists(cwd, "pytest.ini") or _exists(cwd, "tests")
            or _exists(cwd, "conftest.py")
            or _exists(cwd, "pyproject.toml")):
        return TestCommand(
            "python", "python -m pytest -q --no-header",
            description="pytest",
        )

    # Go — go test on the whole module.
    if _exists(cwd, "go.mod"):
        return TestCommand("go", "go test ./...", description="go test ./...")

    # .NET — dotnet test (slower; runs at module scope).
    import glob
    if glob.glob(os.path.join(cwd, "*.sln")) or glob.glob(
        os.path.join(cwd, "**", "*.csproj"), recursive=True
    ):
        return TestCommand(
            "dotnet", "dotnet test --nologo --verbosity quiet",
            description="dotnet test",
        )

    # Plain Python — root/any test_*.py / *_test.py without a pytest config.
    from agent.ci import plain_python  # noqa: PLC0415
    _plain = plain_python.detect(cwd).get("test_cmd") or ""
    if _plain:
        return TestCommand("python", _plain, description="pytest / unittest (plain Python)")

    return TestCommand("unknown", "", skip_reason="unknown_stack")


def should_run(cwd: str) -> tuple[bool, Optional[TestCommand]]:
    """True + the command when the gate is ON and a runnable command was
    detected; False otherwise. The one call sites use — keeps the
    off-by-default + skip-safe logic in one place."""
    if test_gate_mode() == "off":
        return False, None
    cmd = detect_test_command(cwd)
    if cmd.skip_reason or not cmd.command:
        return False, cmd
    return True, cmd
