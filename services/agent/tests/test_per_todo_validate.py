"""Tests for v2.per_todo_validate — Phase 2 L1 cheap per-todo validation.

── 2026-05-19 rewrite (expert-plan Phase 2) ──
L1 is FILE-SCOPED per the expert architecture: each detector returns
a command ONLY when the relevant file extensions changed in the LAST
commit (HEAD~1..HEAD). For stacks where file-scoped typecheck isn't
available (.NET), the detector returns skip_reason and defers to L2
at the next layer boundary.

These tests use `_make_git_ws` instead of `_make_ws` for stacks that
need a git history (TS/Go) so the file-extension filter has something
to match. Stacks that always skip (.NET) or always run (Python uses
runtime substitution) don't need the git history.

Builder /run is mocked via a callable; tests verify:
  - feature flag default-off + env-on
  - stack detection (node-ts / dotnet / go / python / unknown)
  - file-scope skip when relevant extensions didn't change
  - .NET always skipped (deferred to L2)
  - command shape per stack
  - changed-files substitution for the python path
  - ok=True / ok=False / skipped propagation through run_validation
  - timeout handling
"""
from __future__ import annotations

import os
import subprocess
import tempfile
from unittest.mock import patch

from v2 import per_todo_validate as ptv

# ── helper: build a temp "workspace" with the right marker files ────


def _make_ws(files: dict[str, str], dirs: tuple[str, ...] = ()) -> str:
    """Create a tempdir with marker files + dirs. Returns the path.
    Caller is responsible for cleanup (use tempfile.TemporaryDirectory
    via 'with' for that)."""
    d = tempfile.mkdtemp(prefix="ptv_test_")
    for path, content in files.items():
        full = os.path.join(d, path)
        os.makedirs(os.path.dirname(full) or d, exist_ok=True)
        with open(full, "w") as fh:
            fh.write(content)
    for sub in dirs:
        os.makedirs(os.path.join(d, sub), exist_ok=True)
    return d


def _make_git_ws(
    setup_files: dict[str, str],
    changed_files: dict[str, str],
    dirs: tuple[str, ...] = (),
) -> str:
    """Build a temp workspace with a real git history so the
    file-scoped L1 detector has a `git diff HEAD~1 HEAD` to inspect.

    `setup_files` land in the first commit; `changed_files` land in
    the second commit. The detector sees `changed_files` as the
    changed-file list. Use this for any test that needs the TS or Go
    detector to actually produce a command (those detectors skip when
    no .ts/.tsx or .go files appear in the diff).
    """
    d = _make_ws(setup_files, dirs)
    subprocess.run(["git", "init", "-q"], cwd=d, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=d, check=True,
    )
    subprocess.run(["git", "config", "user.name", "test"], cwd=d, check=True)
    subprocess.run(["git", "add", "-A"], cwd=d, check=True)
    subprocess.run(
        ["git", "commit", "-q", "-m", "setup"],
        cwd=d, check=True,
    )
    # Now write the changed files and commit them as the second commit
    # so HEAD~1..HEAD reflects exactly those paths.
    for path, content in changed_files.items():
        full = os.path.join(d, path)
        os.makedirs(os.path.dirname(full) or d, exist_ok=True)
        with open(full, "w") as fh:
            fh.write(content)
    subprocess.run(["git", "add", "-A"], cwd=d, check=True)
    subprocess.run(
        ["git", "commit", "-q", "-m", "changed"],
        cwd=d, check=True,
    )
    return d


# ── feature flag ─────────────────────────────────────────────────────


def test_enabled_default_true():
    # 2026-09-12: enabled globally by default (fail-open cheap type/build check).
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("SQ_PER_TODO_VALIDATE_ENABLED", None)
        assert ptv.enabled() is True


def test_disabled_when_env_false():
    with patch.dict(os.environ, {"SQ_PER_TODO_VALIDATE_ENABLED": "false"}, clear=False):
        assert ptv.enabled() is False


def test_enabled_when_env_set():
    for v in ("1", "true", "yes", "TRUE", "Yes"):
        with patch.dict(os.environ, {"SQ_PER_TODO_VALIDATE_ENABLED": v}):
            assert ptv.enabled() is True


def test_enabled_when_env_unset_or_false():
    for v in ("", "false", "0", "no", "off"):
        with patch.dict(os.environ, {"SQ_PER_TODO_VALIDATE_ENABLED": v}):
            assert ptv.enabled() is False


# ── stack detection: node-ts ────────────────────────────────────────


def test_detect_node_ts_with_changed_ts_files():
    """L1 produces a command when .ts/.tsx files were touched in
    the LAST commit. Uses incremental tsc to reuse .tsbuildinfo
    across rounds in a persistent workspace."""
    ws = _make_git_ws(
        setup_files={"package.json": "{}", "tsconfig.json": "{}"},
        changed_files={"src/foo.ts": "export const x = 1;"},
        dirs=("node_modules",),
    )
    cmd = ptv.detect_validation_command(ws)
    assert cmd.stack == "node-ts"
    assert "tsc --noEmit" in cmd.command
    assert "--skipLibCheck" in cmd.command
    assert "--incremental" in cmd.command
    assert "tsconfig.json" in cmd.command
    assert cmd.skip_reason == ""


def test_detect_node_ts_skipped_when_no_ts_changes():
    """Per expert plan: L1 file-scoped — skip entirely when the todo
    didn't touch .ts/.tsx files (e.g. SCSS-only or config-only edit)."""
    ws = _make_git_ws(
        setup_files={"package.json": "{}", "tsconfig.json": "{}"},
        changed_files={"src/foo.scss": ".x { color: red; }"},
        dirs=("node_modules",),
    )
    cmd = ptv.detect_validation_command(ws)
    assert cmd.stack == "node-ts"
    assert cmd.command == ""
    assert "no .ts/.tsx files changed" in cmd.skip_reason


def test_detect_node_ts_skipped_without_node_modules():
    """L1 needs node_modules/ to resolve types. Without it, the
    detector returns a skip_reason — caller treats as "skipped",
    NOT a failure."""
    ws = _make_ws({"package.json": "{}", "tsconfig.json": "{}"})
    cmd = ptv.detect_validation_command(ws)
    assert cmd.stack == "node-ts"
    assert cmd.command == ""
    assert "no_node_modules" in cmd.skip_reason


def test_detect_node_ts_prefers_tsconfig_json_over_base():
    """When both tsconfig.json AND tsconfig.base.json exist, pick
    the canonical one."""
    ws = _make_git_ws(
        setup_files={
            "package.json": "{}",
            "tsconfig.json": "{}",
            "tsconfig.base.json": "{}",
        },
        changed_files={"src/foo.ts": "export const x = 1;"},
        dirs=("node_modules",),
    )
    cmd = ptv.detect_validation_command(ws)
    assert "-p tsconfig.json" in cmd.command


# ── stack detection: dotnet ─────────────────────────────────────────


def test_detect_dotnet_always_skipped_at_l1():
    """Per expert plan: L1 is not applicable to .NET (no per-file
    typecheck primitive in dotnet CLI). Detector returns skip_reason
    so caller defers to L2 (affected-module build) at the next layer
    boundary. obj/ presence / absence is irrelevant — always skip."""
    ws = _make_ws(
        {"App/App.csproj": "<Project />"},
        dirs=("App/obj",),
    )
    cmd = ptv.detect_validation_command(ws)
    assert cmd.stack == "dotnet"
    assert cmd.command == ""
    assert "L1 not applicable" in cmd.skip_reason
    assert "L2" in cmd.skip_reason


def test_detect_dotnet_skipped_without_obj_dir_too():
    """Same skip reason whether or not obj/ exists — .NET is always
    deferred to L2."""
    ws = _make_ws({"App.csproj": "<Project />"})
    cmd = ptv.detect_validation_command(ws)
    assert cmd.stack == "dotnet"
    assert cmd.command == ""
    assert "L1 not applicable" in cmd.skip_reason


# ── stack detection: go ─────────────────────────────────────────────


def test_detect_go_with_changed_go_files():
    """Go vet runs ONLY on touched packages, not `./...`."""
    ws = _make_git_ws(
        setup_files={"go.mod": "module x"},
        changed_files={"pkg/foo/foo.go": "package foo\n"},
    )
    cmd = ptv.detect_validation_command(ws)
    assert cmd.stack == "go"
    assert cmd.command.startswith("go vet ")
    assert "./pkg/foo" in cmd.command
    assert cmd.skip_reason == ""


def test_detect_go_skipped_when_no_go_changes():
    """Per expert plan: file-scoped — skip when no .go files changed."""
    ws = _make_git_ws(
        setup_files={"go.mod": "module x"},
        changed_files={"README.md": "hi"},
    )
    cmd = ptv.detect_validation_command(ws)
    assert cmd.stack == "go"
    assert cmd.command == ""
    assert "no .go files changed" in cmd.skip_reason


# ── stack detection: python ─────────────────────────────────────────


def test_detect_python_requirements():
    ws = _make_ws({"requirements.txt": ""})
    cmd = ptv.detect_validation_command(ws)
    assert cmd.stack == "python"
    assert "py_compile" in cmd.command
    assert "{files}" in cmd.command


def test_detect_python_pyproject():
    ws = _make_ws({"pyproject.toml": "[project]\nname = 'x'"})
    cmd = ptv.detect_validation_command(ws)
    assert cmd.stack == "python"


# ── stack detection: unknown ────────────────────────────────────────


def test_detect_unknown_stack():
    ws = _make_ws({"README.md": "hi"})
    cmd = ptv.detect_validation_command(ws)
    assert cmd.stack == "unknown"
    assert cmd.command == ""
    assert "unknown_stack" in cmd.skip_reason


# ── run_validation: behavior with mocked builder ────────────────────


def test_run_validation_skipped_propagates():
    """When detect returns skip_reason, run_validation returns
    skipped=True and never calls the runner."""
    ws = _make_ws({"package.json": "{}", "tsconfig.json": "{}"})  # no node_modules
    runner_calls = []

    def _runner(command, cwd, timeout):
        runner_calls.append((command, cwd, timeout))
        return (0, "", "", False)

    result = ptv.run_validation(ws, runner=_runner)
    assert result.ok is True
    assert result.skipped is True
    assert result.stack == "node-ts"
    assert "no_node_modules" in result.skip_reason
    assert runner_calls == []  # runner should NEVER be called


def test_run_validation_success_path():
    """L1 success path: TS detector produces a command, runner returns
    rc=0, result.ok=True. Needs a git history with .ts changes so the
    file-scoped detector emits a real command rather than skipping."""
    ws = _make_git_ws(
        setup_files={"package.json": "{}", "tsconfig.json": "{}"},
        changed_files={"src/app.ts": "export const x = 1;"},
        dirs=("node_modules",),
    )
    runner_calls = []

    def _runner(command, cwd, timeout):
        runner_calls.append((command, cwd, timeout))
        return (0, "stdout-clean", "", False)

    result = ptv.run_validation(ws, runner=_runner)
    assert result.ok is True
    assert result.skipped is False
    assert result.stack == "node-ts"
    assert result.error_output == ""
    assert len(runner_calls) == 1
    cmd, cwd, _t = runner_calls[0]
    assert "tsc --noEmit" in cmd
    assert cwd == ws


def test_run_validation_failure_path_populates_error():
    ws = _make_git_ws(
        setup_files={"package.json": "{}", "tsconfig.json": "{}"},
        changed_files={"src/app.ts": "bad ts"},
        dirs=("node_modules",),
    )
    err = "src/app.ts(10,5): error TS2322: Type 'string' is not assignable to type 'number'."

    def _runner(command, cwd, timeout):
        return (1, "", err, False)

    result = ptv.run_validation(ws, runner=_runner)
    assert result.ok is False
    assert result.skipped is False
    assert result.stack == "node-ts"
    assert "TS2322" in result.error_output
    assert err in result.error_output


def test_run_validation_timeout_marks_failure():
    ws = _make_git_ws(
        setup_files={"package.json": "{}", "tsconfig.json": "{}"},
        changed_files={"src/app.ts": "x"},
        dirs=("node_modules",),
    )

    def _runner(command, cwd, timeout):
        return (-1, "", "killed at deadline", True)

    result = ptv.run_validation(ws, runner=_runner)
    assert result.ok is False
    assert "timed out" in result.error_output.lower()


def test_run_validation_builder_unreachable_is_skipped():
    """If BUILDER_URL isn't set or builder /run unreachable, treat as
    skipped (not failure) — L1 is a BONUS gate, never blocks the
    todo when we can't reach the validator."""
    ws = _make_git_ws(
        setup_files={"package.json": "{}", "tsconfig.json": "{}"},
        changed_files={"src/app.ts": "x"},
        dirs=("node_modules",),
    )

    def _runner(command, cwd, timeout):
        return (-1, "", "BUILDER_URL not set", False)

    result = ptv.run_validation(ws, runner=_runner)
    assert result.ok is True
    assert result.skipped is True
    assert "builder_unreachable" in result.skip_reason


def test_run_validation_python_substitutes_files(monkeypatch):
    """The python path substitutes {files} with the changed-file list
    from git. Empty list → skipped."""
    ws = _make_ws({"requirements.txt": ""})

    # Patch out the git call to return our fixed set
    def _fake_changed(_cwd, ext=".py"):
        return ["a.py", "subdir/b.py"]

    monkeypatch.setattr(ptv, "list_changed_files", _fake_changed)

    runner_calls = []
    def _runner(command, cwd, timeout):
        runner_calls.append(command)
        return (0, "", "", False)

    result = ptv.run_validation(ws, runner=_runner)
    assert result.ok is True
    assert len(runner_calls) == 1
    cmd = runner_calls[0]
    assert "py_compile" in cmd
    assert '"a.py"' in cmd
    assert '"subdir/b.py"' in cmd
    assert "{files}" not in cmd


def test_run_validation_python_skipped_when_no_changed_files(monkeypatch):
    ws = _make_ws({"requirements.txt": ""})
    monkeypatch.setattr(ptv, "list_changed_files", lambda *_a, **_kw: [])

    runner_called = []
    def _runner(command, cwd, timeout):
        runner_called.append(command)
        return (0, "", "", False)

    result = ptv.run_validation(ws, runner=_runner)
    assert result.ok is True
    assert result.skipped is True
    assert "no_changed_python_files" in result.skip_reason
    assert runner_called == []
