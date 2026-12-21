"""v2/per_todo_validate.py — Phase 2 of the build strategy: L1 cheap per-todo validation.

After each todo's executor commits, run a CHEAP type-check / lint
against the workspace BEFORE merging into the integration branch.
Catches "syntax error" / "wrong import" / "type mismatch" class
failures in ~30 seconds instead of waiting for a 5-10 min full
CodeBuild at finalize.

Tier model (from BUILD_STRATEGY.md):
  L0 — no build       (docs/comments only)
  L1 — file-level     (lint, typecheck on touched files)  ← THIS MODULE
  L2 — affected build (later phase)
  L3 — full build     (finalize today)

Commands per stack (intentionally minimal — these are gates, not
full builds):

  Node + TypeScript:
    `npx tsc --noEmit --skipLibCheck`
    Requires node_modules/ on disk (skipped otherwise).

  .NET:
    `dotnet build --no-restore --no-dependencies --verbosity quiet`
    Requires prior `dotnet restore` (skipped otherwise).

  Python:
    `python -m py_compile <files>`  on changed files only.

  Go:
    `go vet ./...`
    Lightweight; doesn't require dependency download.

  Unknown stack:
    Skip — return ok=True with note=`unknown_stack`. We never block
    a todo over a stack we can't validate.

**Feature flag:** `SQ_PER_TODO_VALIDATE_ENABLED` (default false).
Ships behind a flag so we can canary on one tenant before turning
on globally.

**Failure semantics:** when validation fails, this module returns a
`ValidationResult(ok=False, error_output=...)`. The caller (claude_runner)
is responsible for:
  - skipping the Phase 1 merge into integration
  - propagating failure upward as the executor's result
  - the existing auto-retry path in spec_pipeline_v2 then re-runs
    the todo with the validation output as feedback

When the builder service is unavailable (no `BUILDER_URL`), or the
prerequisites are missing (no node_modules, no prior dotnet restore),
the module returns `ok=True, skipped=True` so validation NEVER acts
as a tightening gate on stacks we can't safely check.
"""
from __future__ import annotations

import logging
import os
import subprocess
from dataclasses import dataclass, field
from typing import Callable, Optional

from workspace.child_env import scrubbed_check_output as _scrubbed_check_output

_log = logging.getLogger(__name__)


def enabled() -> bool:
    """Phase 2 feature flag. Default OFF during canary."""
    return os.getenv("SQ_PER_TODO_VALIDATE_ENABLED", "true").strip().lower() in {
        "1", "true", "yes",
    }


# ── 2026-05-19 (expert-plan Phase 2 — L1 file-scoped) ──
# Default timeout TIGHTENED to 60s (was 180s) because L1 is now
# file-scoped per the expert spec:
#   - Python: py_compile on changed .py files (sub-second per file)
#   - TypeScript: tsc --incremental on changed .ts/.tsx (15-30s on
#     warm .tsbuildinfo)
#   - Go: go vet on touched packages (5-15s)
#   - .NET: SKIPPED at L1 — defer to L2 at layer boundary
# Pre-fix this was 180s because the .NET path ran a FULL project build.
# That was wrong (L2 work under the L1 flag) — fixed by skipping .NET
# at this tier entirely.
DEFAULT_TIMEOUT_S = int(os.getenv("SQ_PER_TODO_VALIDATE_TIMEOUT_S", "60") or 60)


@dataclass
class ValidationCommand:
    """A detected (stack, command, prerequisites_met) tuple."""
    stack: str                 # human label: "node-ts" | "dotnet" | "python" | "go"
    command: str               # shell command for builder /run
    timeout_s: int = DEFAULT_TIMEOUT_S
    description: str = ""      # for log lines
    skip_reason: str = ""      # non-empty → caller skips, treats as ok


@dataclass
class ValidationResult:
    ok: bool = True
    skipped: bool = False        # True when we couldn't run for stack/prereq reasons
    stack: str = ""
    command: str = ""
    duration_s: float = 0.0
    error_output: str = ""       # populated on ok=False (stderr tail, capped)
    skip_reason: str = ""        # populated on skipped=True
    extra: dict = field(default_factory=dict)


# ── Stack detection ─────────────────────────────────────────────────


def _file_exists(cwd: str, *parts: str) -> bool:
    return os.path.exists(os.path.join(cwd, *parts))


def _find_first(cwd: str, candidates: list[str]) -> Optional[str]:
    for c in candidates:
        if _file_exists(cwd, c):
            return c
    return None


def detect_validation_command(cwd: str) -> ValidationCommand:
    """Pick the cheapest applicable validation command for the
    workspace at `cwd`.

    ── 2026-05-19 rewrite (expert-plan Phase 2) ──
    L1 is FILE-SCOPED only per the expert architecture
    (project_build_strategy_expert.md): "Lint, format, typecheck on
    TOUCHED FILES only". Stacks where file-level typecheck isn't
    available (e.g. C#) are SKIPPED at L1 and deferred to L2 at the
    next layer boundary. This caps per-todo validation at ~30-60s
    instead of the 3-5 min full project builds the previous shape
    triggered.

    Priority:
      1. .NET (any *.csproj)         → SKIP (defer to L2)
      2. TS w/ node_modules + changes → tsc --noEmit -p tsconfig --incremental
                                         (only when changed files include .ts/.tsx)
      3. Python (req/pyproject)       → py_compile on changed .py files
      4. Go (go.mod)                  → go vet on touched packages only
      5. Fallback                     → skipped (unknown_stack)

    Caller substitutes `{files}` with the changed-file list before
    running. For TS/Go the file list is computed inside the command
    construction below; for Python it's substituted by `run_validation`.
    """
    # ── .NET — SKIP at L1, defer to L2 at the next layer boundary ──
    # C# has no per-file typecheck primitive: every type check requires
    # at least a project compile, which is L2 work. Running it at L1
    # was the bug that froze the pipeline for 18+ specs on 2026-05-18.
    csproj = _find_first_csproj(cwd)
    if csproj:
        return ValidationCommand(
            stack="dotnet",
            command="",
            skip_reason=(
                "L1 not applicable for .NET — no per-file typecheck. "
                "Defer to L2 (affected-module build) at next layer boundary."
            ),
        )

    # ── TypeScript — file-scoped via incremental tsc ──
    has_pkg = _file_exists(cwd, "package.json")
    tsconfig = _find_first(cwd, ["tsconfig.json", "tsconfig.base.json"])
    has_node_modules = _file_exists(cwd, "node_modules")

    if has_pkg and tsconfig:
        if not has_node_modules:
            return ValidationCommand(
                stack="node-ts",
                command="",
                skip_reason="no_node_modules — install hasn't run yet",
            )
        # Only run if .ts/.tsx files actually changed in this todo.
        # If the todo only touched .scss / .html / config, TypeScript
        # typecheck would re-validate untouched code and add latency
        # for no signal. Skip cleanly when there's nothing to check.
        changed_ts = list_changed_files(cwd, exts=(".ts", ".tsx"))
        if not changed_ts:
            return ValidationCommand(
                stack="node-ts",
                command="",
                skip_reason="no .ts/.tsx files changed in this todo",
            )
        # `--incremental` reuses .tsbuildinfo across rounds within the
        # same persistent workspace — second invocation is ~10× faster.
        # `--skipLibCheck` ignores @types errors (not our edit's fault).
        cmd = (
            f"npx --no-install tsc --noEmit --skipLibCheck "
            f"--incremental -p {tsconfig}"
        )
        return ValidationCommand(
            stack="node-ts",
            command=cmd,
            description=(
                f"TypeScript typecheck (incremental) via {tsconfig} "
                f"— {len(changed_ts)} .ts/.tsx changed"
            ),
        )

    # ── Python — already file-scoped (py_compile) ──
    if _file_exists(cwd, "requirements.txt") or _file_exists(cwd, "pyproject.toml"):
        return ValidationCommand(
            stack="python",
            command="python -m py_compile {files}",
            description="py_compile on changed .py files",
            timeout_s=30,  # py_compile is sub-second per file
        )

    # ── Go — touched packages only ──
    if _file_exists(cwd, "go.mod"):
        changed_go = list_changed_files(cwd, exts=(".go",))
        if not changed_go:
            return ValidationCommand(
                stack="go",
                command="",
                skip_reason="no .go files changed in this todo",
            )
        # Derive package list from changed file paths. `./<dir>`
        # syntax tells `go vet` to inspect that specific package.
        pkgs = sorted({(os.path.dirname(f) or ".") for f in changed_go})
        pkgs_arg = " ".join(
            f"./{p}" if p != "." else "." for p in pkgs
        )
        return ValidationCommand(
            stack="go",
            command=f"go vet {pkgs_arg}",
            description=f"go vet on {len(pkgs)} touched package(s)",
        )

    return ValidationCommand(
        stack="unknown",
        command="",
        skip_reason="unknown_stack — no detector matched",
    )


def _find_first_csproj(cwd: str, max_depth: int = 4) -> Optional[str]:
    """Bounded recursive search for ANY `*.csproj`. Stops at the first
    one found. The detector only needs to know "this is a .NET project",
    not which csproj — the build command targets the solution / cwd."""
    skip_dirs = {"node_modules", ".git", "bin", "obj", "packages", ".vs"}
    for root, dirs, files in os.walk(cwd):
        # Depth limit
        rel = os.path.relpath(root, cwd)
        depth = 0 if rel == "." else rel.count(os.sep) + 1
        if depth > max_depth:
            dirs[:] = []
            continue
        dirs[:] = [d for d in dirs if d not in skip_dirs]
        for f in files:
            if f.endswith(".csproj"):
                return os.path.relpath(os.path.join(root, f), cwd)
    return None


def _has_any_obj_dir(cwd: str, max_depth: int = 4) -> bool:
    skip_dirs = {"node_modules", ".git", "packages", ".vs"}
    for root, dirs, _ in os.walk(cwd):
        rel = os.path.relpath(root, cwd)
        depth = 0 if rel == "." else rel.count(os.sep) + 1
        if depth > max_depth:
            dirs[:] = []
            continue
        if "obj" in dirs:
            return True
        dirs[:] = [d for d in dirs if d not in skip_dirs]
    return False


# ── Changed-files helper (for the python path) ──────────────────────


def list_changed_files(
    cwd: str,
    *,
    ext: Optional[str] = None,
    exts: Optional[tuple[str, ...]] = None,
) -> list[str]:
    """Return paths of files modified in the LAST commit on the
    current branch, filtered by file extension.

    ── 2026-05-19 (expert-plan Phase 2) ──
    Accept either `ext=` (single extension, legacy callers) OR
    `exts=` (tuple of extensions, used by the new file-scoped L1
    detector for TS / Go which match multiple file extensions).
    Either form is fine; both forms unspecified returns all changed
    paths regardless of extension.
    """
    try:
        out = _scrubbed_check_output(
            ["git", "diff", "--name-only", "HEAD~1", "HEAD"],
            cwd=cwd, text=True, timeout=10,
        )
    except Exception:
        return []
    # Normalise filter to a tuple. None / empty => match all paths.
    filter_exts: tuple[str, ...] = ()
    if exts:
        filter_exts = tuple(e for e in exts if e)
    elif ext:
        filter_exts = (ext,)
    files = []
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        if filter_exts and not any(line.endswith(e) for e in filter_exts):
            continue
        if os.path.exists(os.path.join(cwd, line)):
            files.append(line)
    return files


# ── Execution ───────────────────────────────────────────────────────


def _run_via_builder(
    command: str, cwd: str, timeout_s: int,
) -> tuple[int, str, str, bool]:
    """Run the L1 validation in the builder sandbox (authenticated, W1).
    Returns (rc, stdout, stderr, timed_out). A sandbox-level failure returns
    (-1, "", "builder_unreachable: <reason>", False) — L1 then SKIPS (it is a
    bonus gate); it never runs the command locally."""
    from integrations.builder_client import BuilderUnavailable, report_unavailable, run_sync
    try:
        res = run_sync(command, cwd, timeout_s)
    except BuilderUnavailable as e:
        report_unavailable("per_todo_validate", e, fallback=False)
        return -1, "", f"builder_unreachable: {e}", False
    return res.returncode, res.stdout[-4000:], res.stderr[-4000:], res.timed_out


def run_validation(
    cwd: str,
    *,
    cmd: Optional[ValidationCommand] = None,
    runner: Optional[Callable[[str, str, int], tuple[int, str, str, bool]]] = None,
) -> ValidationResult:
    """Run L1 validation on `cwd` and return the structured result.

    `cmd`: optional pre-detected command (caller cached it). When None,
    detect via `detect_validation_command(cwd)`.

    `runner`: callable for tests to swap out the builder/run call.
    Signature: `(command, cwd, timeout_s) -> (rc, stdout, stderr,
    timed_out)`. Defaults to the real builder /run client.
    """
    if cmd is None:
        cmd = detect_validation_command(cwd)
    if cmd.skip_reason:
        _log.info(
            "per_todo_validate: skipping stack=%s reason=%s",
            cmd.stack, cmd.skip_reason,
        )
        return ValidationResult(
            ok=True, skipped=True, stack=cmd.stack,
            skip_reason=cmd.skip_reason,
        )

    # Python path needs file substitution
    command = cmd.command
    if "{files}" in command:
        files = list_changed_files(cwd, ext=".py")
        if not files:
            return ValidationResult(
                ok=True, skipped=True, stack=cmd.stack,
                skip_reason="no_changed_python_files",
            )
        # Quote each path defensively even though we know they're git-emitted
        quoted = " ".join(f'"{p}"' for p in files)
        command = command.replace("{files}", quoted)

    import time
    t0 = time.perf_counter()
    run = runner or _run_via_builder
    rc, stdout, stderr, timed_out = run(command, cwd, cmd.timeout_s)
    duration = time.perf_counter() - t0

    if rc == -1 and ("BUILDER_URL not set" in stderr or stderr.startswith(("Connection", "builder_unreachable"))):
        # Builder unreachable → don't block the todo. Treat as skipped.
        return ValidationResult(
            ok=True, skipped=True, stack=cmd.stack, command=command,
            duration_s=duration,
            skip_reason=f"builder_unreachable: {stderr[:200]}",
        )

    if timed_out:
        return ValidationResult(
            ok=False, stack=cmd.stack, command=command,
            duration_s=duration,
            error_output=(
                f"[L1 validation timed out after {cmd.timeout_s}s]\n"
                f"{(stderr or stdout)[-2000:]}"
            ),
        )

    ok = (rc == 0)
    error_output = "" if ok else (stderr or stdout or "(no output)")[-3000:]
    return ValidationResult(
        ok=ok, stack=cmd.stack, command=command,
        duration_s=duration,
        error_output=error_output,
    )


__all__ = [
    "enabled",
    "DEFAULT_TIMEOUT_S",
    "ValidationCommand",
    "ValidationResult",
    "detect_validation_command",
    "list_changed_files",
    "run_validation",
]
