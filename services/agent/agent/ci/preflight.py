"""
agent/ci/preflight.py — Local BUILD before push. Not tests.

The ratchet runs AFTER GitHub CI fails. Preflight runs BEFORE `git push`,
in the same working directory the executor just edited. Goal: catch
compile / bundling errors that the diff introduced — nothing more.

**Preflight does not run tests.** Tests are CI's job, not preflight's.
Reason (user directive, 2026-04-22): `npm test` / `dotnet test` suites
regularly fail for reasons unrelated to the diff (flaky specs, DB /
Redis / HTTP dependencies unavailable inside the agent container,
fixtures that need seed data). Running them in preflight either
(a) passes a broken diff because the failing test was unrelated, or
(b) blocks a good diff on infrastructure the container can't provide.
Either way the signal is wrong. Preflight only checks the build —
GitHub CI is the test authority.

Always non-fatal: if preflight stays red after max_iterations, the caller
pushes anyway with a warning (option A — GitHub CI is still the
ultimate safety net).

Entry point: run_preflight(cwd, project, project_id, original_task,
                           on_status, max_iterations=3)
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional

from agent.ci.ratchet import (
    _inline_fix,
    detect_test_command,
    run_local_test,
)

# Signatures of "the build tool isn't installed" — these are NOT
# self-healable, the model can't `apt install ng`. When the first run
# produces one of these, we must fail preflight with setup_failure=True
# so the caller refuses to push. Observed 2026-04-22 on PR #30: the
# Angular builder sandbox was missing `ng`, preflight self-healed
# nothing, same-error-twice fallback pushed anyway, and a PR with
# 1 random .scss file shipped as "success."
_MISSING_TOOL_RE = re.compile(
    r"(?:sh:\s*\d+:\s*|/bin/sh:\s+\d+:\s+|zsh:\s+\d+:\s+|bash:\s+)?"
    r"(?:command\s+not\s+found|not\s+found|No\s+such\s+file\s+or\s+directory):?\s*"
    r"([\w.-]+)?"
    r"|([\w.-]+):\s*(?:command\s+not\s+found|not\s+found)",
    re.IGNORECASE,
)
# Tools preflight relies on — if any of these is the "missing" token
# we have high confidence it's a sandbox setup issue. Anything else
# could be the USER's code missing a file, so we only mark as
# setup_failure when a well-known build tool is the missing token.
_KNOWN_BUILD_TOOLS = frozenset({
    "ng", "npm", "npx", "yarn", "pnpm", "bun",
    "dotnet", "msbuild", "nuget",
    "python", "python3", "pip", "pip3", "pytest", "poetry", "uv",
    "go", "cargo", "rustc",
    "mvn", "gradle", "gradlew",
    "make", "cmake", "bazel",
    "tsc", "vite", "webpack", "rollup",
})


def _detect_missing_tool(error_output: str) -> str:
    """Return the name of a missing build tool if the error output
    indicates one, else empty string. Only returns a name when the
    missing token is in `_KNOWN_BUILD_TOOLS` — avoids false positives
    on user-code errors like `import: not found` or `file.tsx: not
    found` which are real diff failures the agent CAN fix.
    """
    if not error_output:
        return ""
    # W1: the builder sandbox itself was unavailable (no local fallback any
    # more) — infra, not a code error; never let the model "fix" it.
    from integrations.builder_client import SANDBOX_UNAVAILABLE_TOOL, UNAVAILABLE_MARKER
    if UNAVAILABLE_MARKER in error_output[:2000]:
        return SANDBOX_UNAVAILABLE_TOOL
    from integrations.build_memory import OOM_TOOL, is_oom_marked  # noqa: PLC0415 — fix #8b
    if is_oom_marked(error_output):
        return OOM_TOOL   # out of memory even after the low-memory retry: not a code error
    for m in _MISSING_TOOL_RE.finditer(error_output[:2000]):
        # Either of the two capture groups
        tok = (m.group(1) or m.group(2) or "").strip().lower()
        if tok and tok in _KNOWN_BUILD_TOOLS:
            return tok
    return ""


# Patterns that indicate node_modules is missing OR an npm package
# couldn't be resolved at build time. These are NOT model-fixable (no
# code edit installs a package), but they ARE infra-fixable: running
# `npm install` once usually resolves the chain. So preflight runs npm
# install up to once per call before deciding setup_failure.
#
# Observed examples that must match:
#   - "Could not find the '@angular-devkit/build-angular'"
#   - "Cannot find module 'react'" / "Cannot find package 'react'"
#   - "Module not found: Error: Can't resolve 'X'"
#   - "ERR_MODULE_NOT_FOUND"
#   - "Node packages may not be installed. Try installing with 'npm install'"
_MISSING_PACKAGE_RE = re.compile(
    r"(?:"
    r"Could\s+not\s+find\s+the\s+['\"]@[\w./-]+['\"]?"        # Angular CLI variant
    r"|Cannot\s+find\s+(?:module|package)\s+['\"]@?[\w./-]+['\"]?"
    r"|Module\s+not\s+found:?\s*Error:?\s*Can'?t\s+resolve\s+['\"][@\w./-]+['\"]?"
    r"|ERR_MODULE_NOT_FOUND"
    r"|Node\s+packages\s+may\s+not\s+be\s+installed"
    r"|MODULE_NOT_FOUND"
    # Python — `ModuleNotFoundError: No module named 'django'` etc. Lets
    # the install self-heal fire for Python build_cmds (manage.py check /
    # compileall) when requirements aren't installed in the sandbox,
    # instead of failing the PR with a false "build broken".
    r"|ModuleNotFoundError"
    r"|No\s+module\s+named\s+['\"][\w.]+['\"]"
    r")",
    re.IGNORECASE,
)


def _detect_missing_packages(error_output: str) -> bool:
    """True if the error indicates node_modules / npm packages are missing
    (auto-fixable by `npm install`)."""
    if not error_output:
        return False
    return bool(_MISSING_PACKAGE_RE.search(error_output[:4000]))


# Regexes for extracting concrete (file, line, error) entries from
# build output across the toolchains SquadCode customers actually use.
# Each regex captures groups that turn into (file, line, col, code, message).
# Conservative — false positives produce extra entries in the "must fix"
# list (harmless), false negatives let errors slip through unflagged
# (worse). Tuned against real customer build logs (Angular 17/18, Vite,
# Next.js, plain TS, ESLint, Python, .NET).

# TypeScript / Angular / Vite-style:
#   src/foo.ts(42,5): error TS2304: Cannot find name ...
_TS_ERROR_RE = re.compile(
    r"^(?P<file>[\w\-./@\\]+\.(?:ts|tsx|js|jsx|mjs|cjs|html|scss|css|vue|svelte))"
    r"\((?P<line>\d+),(?P<col>\d+)\)"
    r":\s*(?:error\s+)?(?P<code>[A-Z]+\d+)?\s*:?\s*(?P<msg>.*?)$",
    re.MULTILINE,
)

# Vite/esbuild-style block:
#   ✘ [ERROR] NG8002: Can't bind to 'showPercentage' ...
#       src/foo.html:32:16:
_VITE_BLOCK_FILE_RE = re.compile(
    r"^\s*(?P<file>[\w\-./@\\]+\.(?:ts|tsx|js|jsx|mjs|cjs|html|scss|css|vue|svelte))"
    r":(?P<line>\d+):(?P<col>\d+):",
    re.MULTILINE,
)

# ESLint-style:
#   /abs/or/rel/path/foo.ts
#     12:34  error  Some message  some-rule
_ESLINT_ROW_RE = re.compile(
    r"^\s*(?P<line>\d+):(?P<col>\d+)\s+(?:error|warning)\s+(?P<msg>.+?)\s+\S+\s*$",
    re.MULTILINE,
)

# Python-style traceback:
#   File "/path/to/foo.py", line 42, in bar
_PY_TRACEBACK_RE = re.compile(
    r"^\s*File\s+\"(?P<file>[^\"]+\.py)\",\s*line\s+(?P<line>\d+)",
    re.MULTILINE,
)

# .NET / C#:
#   /src/Foo.cs(42,5): error CS1002: ; expected
_DOTNET_ERROR_RE = re.compile(
    r"^(?P<file>[\w\-./@\\]+\.(?:cs|fs|vb))"
    r"\((?P<line>\d+),(?P<col>\d+)\)"
    r":\s*error\s+(?P<code>[A-Z]+\d+)\s*:\s*(?P<msg>.*?)$",
    re.MULTILINE,
)

# Build-system noise we want to skip when extracting "files at fault".
_NOISE_PATH_PREFIXES = (
    "node_modules/", "dist/", "build/", ".angular/", ".next/",
    ".nuxt/", ".cache/", "__pycache__/", ".venv/", ".pytest_cache/",
    "obj/", "bin/", "target/", ".git/",
)


@dataclass
class _ParsedError:
    """One concrete error extracted from build output."""
    file: str
    line: int = 0
    col: int = 0
    code: str = ""
    message: str = ""

    def render(self) -> str:
        """One-line rendering for the model — short, deterministic, citable."""
        loc = f"{self.file}"
        if self.line:
            loc += f":{self.line}"
            if self.col:
                loc += f":{self.col}"
        head = f"  • {loc}"
        if self.code:
            head += f"  [{self.code}]"
        if self.message:
            # Cap message length so the must-fix list doesn't bloat the
            # prompt for builds with hundreds of errors.
            head += f"  — {self.message[:140]}"
        return head


# preflight-cb-path (Alex 2026-11-25, acmev1#159): a CodeBuild error line names
# «/codebuild/output/src1549893634/src/ACA.Services/Services/PaymentsService.cs»; the generic «/src/» marker below
# kept «src/ACA.Services/…», a path that does not exist in the repo — the must-fix list pointed the build fixer at a
# missing file and the targeting check said it «edited none of the failing files» although it edited the right one.
# The CodeBuild checkout prefix is removed whole first. "off" = the previous behaviour.
_CB_PREFIX_RE = re.compile(r"^.*?/codebuild/output/[^/]+/src/")


def _cb_path_on() -> bool:
    try:
        return True
    except Exception as e:  # noqa: BLE001
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("squadcode.preflight").debug("preflight.cb_path_flag_failed", error=type(e).__name__)
        return True


def _normalize_path(p: str) -> str:
    """Strip leading `./`, normalize backslashes, drop volume prefixes."""
    p = p.strip().replace("\\", "/")
    if "/codebuild/output/" in p and _cb_path_on():
        stripped = _CB_PREFIX_RE.sub("", p, count=1)
        if stripped and stripped != p:
            return stripped
    while p.startswith("./"):
        p = p[2:]
    # Strip absolute path prefix back to a repo-relative-looking form
    # so the model can locate the file via search_codebase.
    for marker in ("/src/", "/services/", "/app/"):
        if marker in p:
            p = p[p.index(marker) + 1:]
            break
    return p


def _extract_failing_errors(error_output: str, *, max_entries: int = 12) -> list[_ParsedError]:
    """Parse the build output and return a list of concrete failing
    errors with file:line:col citations. Capped at `max_entries` to
    keep the must-fix prompt section bounded.

    Multi-toolchain coverage: TS / Angular / Vite / esbuild / ESLint /
    Python / .NET. False-positives are preferable to false-negatives —
    the model gets one extra "fix this" hint on a noise line, but every
    REAL error is surfaced explicitly.

    Builds that emit no parseable errors (Docker layer fail, infra
    timeout, missing tool) → returns []; caller falls back to the
    legacy "fix from raw error block" path.
    """
    if not error_output:
        return []
    out: list[_ParsedError] = []
    seen: set[tuple[str, int, int, str]] = set()

    def _add(file: str, line: int, col: int, code: str, msg: str) -> None:
        f = _normalize_path(file)
        if not f or any(f.startswith(noise) for noise in _NOISE_PATH_PREFIXES):
            return
        key = (f, line, col, code)
        if key in seen:
            return
        seen.add(key)
        out.append(_ParsedError(file=f, line=line, col=col, code=code, message=msg))

    # 1. TypeScript / Angular / Vite-style file(line,col): error CODE: msg
    for m in _TS_ERROR_RE.finditer(error_output):
        try:
            _add(m.group("file"), int(m.group("line")), int(m.group("col")),
                 (m.group("code") or "").strip(), (m.group("msg") or "").strip())
        except Exception:
            continue
        if len(out) >= max_entries:
            return out

    # 2. Vite/esbuild block-form file:line:col:
    for m in _VITE_BLOCK_FILE_RE.finditer(error_output):
        try:
            _add(m.group("file"), int(m.group("line")), int(m.group("col")), "", "")
        except Exception:
            continue
        if len(out) >= max_entries:
            return out

    # 3. .NET file(line,col): error CSxxxx
    for m in _DOTNET_ERROR_RE.finditer(error_output):
        try:
            _add(m.group("file"), int(m.group("line")), int(m.group("col")),
                 (m.group("code") or "").strip(), (m.group("msg") or "").strip())
        except Exception:
            continue
        if len(out) >= max_entries:
            return out

    # 4. Python tracebacks — find the LAST file in each traceback
    # (innermost call usually owns the bug).
    for m in _PY_TRACEBACK_RE.finditer(error_output):
        try:
            _add(m.group("file"), int(m.group("line")), 0, "", "")
        except Exception:
            continue
        if len(out) >= max_entries:
            return out

    return out


def _failing_files(errors: list[_ParsedError]) -> list[str]:
    """Distinct, ordered list of file paths the build is failing on."""
    seen: set[str] = set()
    out: list[str] = []
    for e in errors:
        if e.file not in seen:
            seen.add(e.file)
            out.append(e.file)
    return out


def _pick_status_summary(error_output: str, max_chars: int = 280) -> str:
    """Choose the most informative one-line summary of a build error
    for the customer-facing "Preflight #N: building, fixing..." status.

    `error_output` is composed by build_runner.py as multiple lines:
      [CodeBuild status=FAILED exit=None build_id=<long-id> duration=...]
      [failed phase] BUILD: FAILED — <real reason>
      <log tail — possibly multi-line>

    Strategy:
      1. Prefer the `[failed phase]` line — it carries the actual reason.
      2. Fall back to the first non-empty, non-status-header line of the
         log tail.
      3. Last resort: trim the status header to fit (better than blank).

    Customer-visible failure 2026-05-07: this used to be `[:100]` which
    truncated mid-build_id and never showed the failure reason.
    """
    if not error_output:
        return ""
    lines = [_l.strip() for _l in (error_output or "").splitlines() if _l.strip()]
    if not lines:
        return error_output.strip()[:max_chars]

    # 1. Prefer the [failed phase] line.
    for _line in lines:
        if _line.startswith("[failed phase]"):
            return _line[:max_chars]

    # 2. First substantive line that isn't the [CodeBuild status=...] header.
    for _line in lines:
        if _line.startswith("[CodeBuild "):
            continue
        if _line.startswith("[no log") or _line.startswith("[runner-error]"):
            return _line[:max_chars]
        # Skip pure progress noise / build-context headers.
        if _line.startswith("DOWNLOAD_SOURCE:") or _line.startswith("PROVISIONING:"):
            continue
        return _line[:max_chars]

    # 3. Trim the header — at least show the build_id intact.
    return lines[0][:max_chars]


def _detect_package_manager(cwd: str) -> tuple[str, list[str]]:
    """Pick the package manager + install command for a workspace.

    Looks at lockfile presence; falls back to plain `npm install`. Returns
    (label, command_argv). Label is human-readable for logs.
    """
    import os
    try:
        # Python deps FIRST — a Django/Python repo may also carry a
        # package.json for frontend assets, but the build_cmd preflight
        # runs (manage.py check / compileall) needs pip deps, not npm.
        if os.path.isfile(os.path.join(cwd, "requirements.txt")):
            return ("pip", ["pip", "install", "-r", "requirements.txt"])
        if os.path.isfile(os.path.join(cwd, "pyproject.toml")) or \
           os.path.isfile(os.path.join(cwd, "setup.py")):
            return ("pip", ["pip", "install", "-e", "."])
        if os.path.isfile(os.path.join(cwd, "pnpm-lock.yaml")):
            return ("pnpm", ["pnpm", "install", "--no-frozen-lockfile"])
        if os.path.isfile(os.path.join(cwd, "yarn.lock")):
            return ("yarn", ["yarn", "install"])
        if os.path.isfile(os.path.join(cwd, "bun.lockb")):
            return ("bun", ["bun", "install"])
    except Exception:
        pass
    # Default — works even with no lockfile. --legacy-peer-deps sidesteps
    # the peer-dep storms that plague Angular projects.
    return ("npm", ["npm", "install", "--legacy-peer-deps", "--no-audit", "--no-fund"])


async def _maybe_install_packages(
    cwd: str,
    on_status: Optional[Callable[[str], Awaitable[None]]] = None,
) -> tuple[bool, str]:
    """Run the project's package install command once. Returns (ok, error_tail)."""
    label, argv = _detect_package_manager(cwd)
    if on_status:
        await on_status(f"📦 Installing {label} packages (one-time, build needs them)...")
    # 8-min budget — Angular installs on cold caches can crawl.
    result = await asyncio.get_event_loop().run_in_executor(
        None, lambda: run_local_test(cwd, " ".join(argv), timeout=480)
    )
    if result.passed:
        if on_status:
            await on_status(f"✅ {label} install OK ({result.duration_seconds}s)")
        return True, ""
    err_tail = (result.error_output or "")[-1000:]
    if on_status:
        await on_status(
            f"❌ {label} install failed — refusing to push. "
            f"Tail: {err_tail[:300].replace(chr(10), ' ')}"
        )
    return False, err_tail


@dataclass
class PreflightResult:
    """Outcome of a preflight run."""
    green: bool                          # all verify commands passed
    skipped: bool = False                # no build/test command detected
    iterations: int = 0                  # self-heal iterations used (0 if green on first try)
    last_error: str = ""                 # test output of the final failed run
    failed_command: str = ""             # build_cmd / test_cmd that last failed
    files_changed: list[str] = field(default_factory=list)  # files touched during self-heal
    # setup_failure=True means the build tool itself is missing from
    # the sandbox (`ng: not found`, `npm: not found`, etc.). The
    # preflight never actually verified anything; the caller MUST
    # refuse to push, since "CI will triage" is a lie — CI wouldn't
    # have triaged a build that was never run here. Separated from a
    # regular red build because the policy for regular red is
    # "push anyway and let CI triage"; for setup_failure the policy
    # is "fail loud, do not push, admin fixes the sandbox."
    setup_failure: bool = False
    missing_tool: str = ""               # e.g. "ng" / "npm" / "dotnet"
    # 2026-10-29 self build+test (agent/ci/selftest.py): at the finalize build a repo
    # WITHOUT CI also gets its tests run. green|red|none|unavailable|ci|off|not_run.
    tests: str = "not_run"
    test_error: str = ""
    test_command: str = ""
    # pytest #14853 run 2: the repo's own linters / type checkers (agent/ci/static_checks.py), new errors only.
    # none | clean | red | not_run | off
    static: str = "none"
    static_summary: str = ""
    static_tools: str = ""
    static_chat: str = ""          # «Static checks: round 1 6→2, round 2 2→0 ✅» (agent/ci/static_repair.py)
    # the strict «ready» gate (MCP python-sdk #156, pytest #14853 run 5): the repo's own tests vs the base, the request's
    # items vs the diff, a clean-environment install + import — each green | red | not_run | none | off
    tests_summary: str = ""
    tests_new: list = field(default_factory=list)
    requirements: str = "none"
    requirements_summary: str = ""
    requirements_missing: list = field(default_factory=list)
    pkg_import: str = "none"
    pkg_import_summary: str = ""
    # judges' page 25 Dec 2026: every plan step's «Done when» evidence in the change (v2/step_evidence.py)
    steps: str = "none"
    steps_summary: str = ""
    steps_missing: list = field(default_factory=list)
    gate_lines: list = field(default_factory=list)   # one «✅ / ❌ / ⚠️ check: what» line per check, for the verdict


def _sib_guard(cwd: str, fixed: list) -> list:
    """sq-sibbuild: the self-heal edits only the PR repo — never a sibling repo laid next to it for the build."""
    from integrations.sibling_source import guard_edits  # noqa: PLC0415
    return guard_edits(cwd, fixed)


async def _verify_with_ratchet(
    cwd: str,
    project_id: str,
    original_task: str,
    phase: str,              # "build" | "test" — purely for status messages
    command: str,
    max_iterations: int,
    on_status: Optional[Callable[[str], Awaitable[None]]],
    spec_id: str = "",       # forwarded to CodeBuild for S3 keying + cost attribution
    tenant_id: str = "",     # gates the codebuild_runner flag check
    todo_idx: Optional[int] = None,  # loop-trace key (None for per-project finalize build)
) -> tuple[bool, str, list[str], int, str]:
    """
    Run `command` locally. If it fails, self-heal up to max_iterations.
    Returns (green, last_error, files_touched, iterations_used, missing_tool).
    `missing_tool` is non-empty only when the first run failed with a
    known-build-tool "command not found" signature — meaning the
    sandbox is missing the tool and self-heal is pointless.

    When `flags.codebuild_runner` is on for the tenant, every build call
    routes through AWS CodeBuild (deterministic env, no missing-tool
    failures). When off, falls back to the local builder unchanged.
    """
    files_touched: list[str] = []

    # ── Loop Timeline (operator-only, 2026-06-13) ────────────────────
    # Persist this preflight self-heal episode + each build iteration.
    # All no-ops unless loop-trace-enabled is on; every call swallows
    # its own errors. `_lt_finish` is a one-liner used before each of the
    # function's many returns so no exit path is missed.
    try:
        from v2 import loop_trace as _lt  # noqa: PLC0415
        _lt_run = _lt.start_loop_run(
            loop_type="preflight_build", stage="build",
            spec_id=spec_id, todo_idx=todo_idx,
            project_id=project_id, tenant_id=tenant_id,
            detail={"command": command, "phase": phase},
        )
    except Exception:
        _lt = None  # type: ignore
        _lt_run = None

    def _lt_finish(outcome: str, iters: int, **extra) -> None:
        if not _lt_run or _lt is None:
            return
        try:
            _lt.finish_loop_run(
                _lt_run, outcome=outcome, iteration_count=iters,
                detail_update=(extra or None),
            )
        except Exception:
            pass

    # Lazy import — avoids loading boto3 unless CodeBuild path used
    from integrations.build_runner import run_build as _run_build_routed

    # Per-project compute override. Set via:
    #   UPDATE projects SET settings = settings ||
    #     '{"codebuild_compute":"BUILD_GENERAL1_MEDIUM"}'::jsonb
    #   WHERE id = '<project_id>';
    # for tenants whose builds OOM on the default SMALL (3 GB) compute —
    # e.g. Angular monorepos where `npm ci` spawns out of memory.
    _compute_override: Optional[str] = None
    _project_settings: dict = {}
    try:
        from db import get_by_id as _get_by_id
        _proj = _get_by_id("projects", project_id) if project_id else None
        if _proj and isinstance(_proj.get("settings"), dict):
            _project_settings = _proj["settings"]
            _compute_override = _project_settings.get("codebuild_compute") or None
    except Exception as _e:  # noqa: BLE001
        # DB read must never break preflight — fall back to default compute.
        print(f"[preflight] could not read project settings: {_e}", flush=True)

    # Workspace-shape pre-detection (founder rule 2026-05-19: never decide compute size by paying for a failed build).
    # 2026-12-13 (acmev1, Roslyn OOM on MEDIUM on every build): a tier already set on the project is a FLOOR,
    # never a ceiling — the shape scan runs every time and a bigger shape tier wins (persisted only when the stored
    # value was Squad's own auto_shape pick or nothing; an operator's value stays as written).
    if project_id:
        try:
            from integrations.build_compute import detect_shape_tier, flag_enabled, tier_rank
            if flag_enabled():
                _tier, _reasons = detect_shape_tier(cwd)
                _had = _compute_override
                if _tier and tier_rank(_tier) > tier_rank(_had):
                    _compute_override = _tier
                    print(
                        f"[preflight] auto-compute shape detected {_tier} "
                        f"for project={project_id[:12]} — "
                        f"rules={_reasons.get('matched_rules')}",
                        flush=True,
                    )
                    # Persist back so operators see the value (an operator's floor stays as written). Non-fatal.
                    try:
                        from db import update as _db_update
                        _new_settings = dict(_project_settings)
                        _new_settings["codebuild_compute"] = _tier
                        _new_settings["codebuild_compute_source"] = "auto_shape"
                        if not _had or _project_settings.get("codebuild_compute_source") == "auto_shape":
                            _db_update("projects", project_id, {"settings": _new_settings})
                    except Exception as _pe:  # noqa: BLE001
                        print(
                            f"[preflight] could not persist auto-compute tier: {_pe}",
                            flush=True,
                        )
        except Exception as _e:  # noqa: BLE001
            print(f"[preflight] auto-compute shape skipped: {_e}", flush=True)

    async def _build(cmd: str, *, label: str = "") -> "LocalTestResult":  # noqa: F821
        """Routes via CodeBuild or local based on the flag."""
        return await _run_build_routed(
            cwd, cmd,
            spec_id=spec_id, project_id=project_id,   # sq-sibbuild: sibling repos its build files reference
            tenant_id=tenant_id,
            build_label=label,
            on_phase=None,  # could surface phase to on_status later
            compute_type=_compute_override,
        )

    # Log the actual routing decision so logs tell the truth instead
    # of always claiming "running locally". Pre-2026-05-01 this string
    # was hardcoded — operators couldn't tell whether codebuild ran or
    # the local path fell through. Now: explicit. The expensive path
    # (codebuild.enabled) is cheap (one DB read for the flag).
    try:
        from integrations import codebuild as _cb_check
        _via = "CodeBuild" if _cb_check.enabled(tenant_id=tenant_id) else "local builder"
    except Exception:
        _via = "local builder"
    print(
        f"[preflight] {phase} via {_via} "
        f"(tenant={tenant_id[:16] or '<empty>'})",
        flush=True,
    )

    if on_status:
        await on_status(f"🧪 Preflight: running {phase} via {_via} (`{command}`)...")

    result = await _build(command, label=f"{phase}_initial")
    if result.passed:
        if on_status:
            await on_status(f"✅ Preflight {phase} passed ({result.duration_seconds}s)")
        if _lt_run and _lt is not None:
            try:
                _lt.log_loop_iteration(
                    _lt_run, iteration_number=0, passed=True,
                    latency_ms=int((getattr(result, "duration_seconds", 0) or 0) * 1000),
                    spec_id=spec_id, tenant_id=tenant_id,
                    detail={"phase": "initial", "build_duration_s": getattr(result, "duration_seconds", None)},
                )
            except Exception:
                pass
        _lt_finish("ok", 0)
        return True, "", [], 0, ""

    # ── Setup-failure detection — fail loud, do NOT self-heal ──
    # If the build tool itself is missing from the sandbox, the model
    # can't fix it via code edits. Running iterations would just
    # produce the same "command not found" repeatedly. Return early
    # with missing_tool set so the caller can surface the real
    # problem and refuse to push.
    _missing = _detect_missing_tool(result.error_output)
    if _missing:
        if on_status:
            await on_status(
                f"❌ Preflight: `{_missing}` is not installed in the "
                f"builder sandbox. Cannot verify the build — refusing "
                f"to push. Ops: install {_missing} in the builder "
                f"image, or route this project to a different sandbox."
            )
        _lt_finish("failed", 0, missing_tool=_missing)
        return False, result.error_output, [], 0, _missing

    # ── Auto-install packages on first-run resolution failures ──
    # The model can't `npm install` via a code edit — but the runner
    # can. When the first build fails because node_modules / packages
    # aren't there, run the project's package manager once before
    # entering the self-heal loop. This is the most common cause of
    # "always stops here" build loops on Angular / React projects and
    # was previously chewing up to 3 model fix attempts before timing
    # out on the same error.
    _packages_installed = False
    if _detect_missing_packages(result.error_output):
        ok, install_err = await _maybe_install_packages(cwd, on_status)
        if not ok:
            # Install itself failed → infra problem, not code; refuse to push.
            _lt_finish("failed", 0, missing_tool="node_modules", phase="install")
            return False, install_err or result.error_output, [], 0, "node_modules"
        _packages_installed = True
        # Retry the build now that packages are present.
        if on_status:
            await on_status(f"🧪 Preflight: re-running {phase} after install...")
        result = await _build(command, label=f"{phase}_after_install")
        if result.passed:
            if on_status:
                await on_status(f"✅ Preflight {phase} passed after install ({result.duration_seconds}s)")
            _lt_finish("ok", 0, phase="after_install")
            return True, "", [], 0, ""
        # Still failing — fall through to self-heal loop.

    current_error = result.error_output
    prev_error_sig = _error_signature(current_error)
    # Convergence: abort only after 2 CONSECUTIVE iterations produce the
    # exact same error sig. The first repeat is normal — the model often
    # only fixes part of the root cause on attempt #1. Aborting on the
    # first repeat (the old behaviour) wasted productive retries. Two
    # consecutive repeats = self-heal genuinely stuck → stop.
    same_error_streak = 0
    # buildfix-errors-first (acmev1#159): infra OOM never reaches the model; a converging fixer gets more rounds
    _bfr = _bfe_rounds(max_iterations)
    iteration = 0
    while iteration < _bfr.limit:
        iteration += 1
        if _bfr.infra(current_error):
            _lt_finish("failed", iteration - 1, halt="infra_oom")
            return False, current_error, files_touched, iteration - 1, ""
        if on_status:
            # The most informative line (prefer `[failed phase]`), never the status line (2026-05-07).
            _summary = _pick_status_summary(current_error)
            await on_status(f"🔧 Preflight #{iteration}: {phase} failed, fixing... ({_summary})")

        # Parse the error output into a structured must-fix list so the
        # model can't skim and hand-wave a "fix" that doesn't address
        # the actual failures. Customer-visible failure 2026-05-07: model
        # got vague "build failed" prompt and edited unrelated code; the
        # original errors persisted and the build stayed red. With this
        # in place, every concrete (file, line, code, message) entry is
        # explicit in the prompt and verified after the fix attempt.
        _parsed_errors = _extract_failing_errors(current_error, max_entries=12)
        _must_fix_files = _failing_files(_parsed_errors)
        if _parsed_errors:
            _must_fix_block = (
                "### MUST FIX — every error below must no longer appear after your edit:\n\n"
                + "\n".join(e.render() for e in _parsed_errors)
                + "\n"
            )
        else:
            _must_fix_block = (
                "### MUST FIX\n"
                "(Could not extract specific file:line errors from the build "
                "output — read the full error block below and infer the "
                "failing locations yourself.)\n"
            )

        fix_task = (
            f"## Local {phase.capitalize()} Failure — Preflight Fix (iteration {iteration})\n\n"
            f"The code fails the local {phase} step. Fix it before the PR is pushed.\n\n"
            f"### Command\n```\n{command}\n```\n\n"
            f"{_must_fix_block}\n"
            f"### Full Error Output\n```\n{current_error[:_bfr.err_chars]}\n```\n\n"
            f"### Original Task\n{original_task[:500]}\n\n"
            f"### Instructions\n"
            f"1. READ the error carefully — it tells you exactly what's wrong.\n"
            f"2. For EACH item in the MUST FIX list above, open the cited "
            f"   file and resolve the specific error at the cited line. Do "
            f"   NOT skip any of them — partial fixes leave the build red.\n"
            f"3. Fix ONLY what the errors report — minimum change. No "
            f"   refactoring, no scope creep.\n"
            f"4. If a fix requires touching a different file (e.g. updating "
            f"   a component's @Input declaration to match a template "
            f"   binding), that's allowed — but cite which MUST-FIX entry "
            f"   it resolves.\n"
            f"5. Do NOT run git commit/push — the framework handles that.\n"
            f"6. Do NOT run the {phase} yourself — the framework verifies "
            f"   after your edit.\n"
        ) + _bfr.hints(_parsed_errors)

        fixed = _bfr.protect(cwd, _sib_guard(cwd, await _inline_fix(cwd=cwd, fix_task=fix_task, project_id=project_id)))
        if not fixed:
            # Agent made no changes — can't progress further
            if on_status:
                await on_status(f"⚠️ Preflight #{iteration}: agent made no changes, stopping loop")
            if _lt_run and _lt is not None:
                try:
                    _lt.log_loop_iteration(
                        _lt_run, iteration_number=iteration, passed=False,
                        spec_id=spec_id, tenant_id=tenant_id,
                        summary="agent made no changes",
                        detail={"no_changes": True, "error_summary": current_error[:2000]},
                    )
                except Exception:
                    pass
            _lt_finish("failed", iteration, halt="agent_no_changes")
            return False, current_error, files_touched, iteration, ""

        for f in fixed:
            if f not in files_touched:
                files_touched.append(f)

        # Targeting check: edited none of the failing files → log loudly (no abort: a shared definition may be the fix).
        if _must_fix_files:
            _edited_lower = {f.lower().replace("\\", "/") for f in fixed}
            _must_lower = {f.lower() for f in _must_fix_files}
            _hit = _edited_lower & _must_lower
            _missed = _must_lower - _edited_lower
            if not _hit:
                # Agent edited files but NONE were among the failing ones.
                # That's almost always wrong (only valid case: shared
                # definition file that propagates). Surface clearly.
                print(
                    f"[preflight] WARN iter={iteration}: agent edited "
                    f"{len(fixed)} file(s) but NONE are in the must-fix "
                    f"set ({len(_must_fix_files)} failing files). "
                    f"Edited: {sorted(fixed)[:5]}. "
                    f"Should have touched: {sorted(_must_fix_files)[:5]}.",
                    flush=True,
                )
            elif _missed:
                print(
                    f"[preflight] iter={iteration}: agent hit "
                    f"{len(_hit)}/{len(_must_fix_files)} must-fix files. "
                    f"Untouched: {sorted(_missed)[:5]}",
                    flush=True,
                )

        if on_status:
            await on_status(f"🧪 Preflight #{iteration}: re-running {phase}...")

        result = await _build(command, label=f"{phase}_iter{iteration}")

        # Per-iteration loop-trace row: what the build saw + what the
        # model fixed this round. Operator-only; raw. The errors recorded
        # are the PRE-fix errors (`_parsed_errors`) the model was asked to
        # fix; `passed` reflects whether THIS build went green.
        if _lt_run and _lt is not None:
            try:
                _lt.log_loop_iteration(
                    _lt_run, iteration_number=iteration,
                    passed=bool(result.passed),
                    latency_ms=int((getattr(result, "duration_seconds", 0) or 0) * 1000),
                    summary=("" if result.passed else _pick_status_summary(result.error_output)),
                    spec_id=spec_id, tenant_id=tenant_id,
                    detail={
                        "parsed_errors": [
                            {"file": e.file, "line": e.line, "col": e.col,
                             "code": e.code, "message": e.message}
                            for e in _parsed_errors
                        ],
                        "files_fixed": list(fixed),
                        "build_duration_s": getattr(result, "duration_seconds", None),
                        "error_summary": ("" if result.passed else result.error_output[:2000]),
                    },
                )
            except Exception:
                pass

        if result.passed:
            if on_status:
                await on_status(
                    f"✅ Preflight #{iteration}: {phase} passed ({result.duration_seconds}s)"
                )
            _lt_finish("ok", iteration)
            return True, "", files_touched, iteration, ""

        # If the new error is a missing-package error AND we already
        # tried one install at the top, this is genuinely an infra
        # problem the model can't fix. Stop wasting iterations.
        if _detect_missing_packages(result.error_output) and _packages_installed:
            if on_status:
                await on_status(
                    f"❌ Preflight #{iteration}: still missing packages after install — "
                    f"refusing to push. Likely a corrupted lockfile or private "
                    f"registry credentials missing in the builder."
                )
            _lt_finish("failed", iteration, missing_tool="node_modules")
            return False, result.error_output, files_touched, iteration, "node_modules"

        # Same for missing-tool errors that surface mid-loop (rare but
        # observed when a fix accidentally blows away node_modules).
        _mid_missing = _detect_missing_tool(result.error_output)
        if _mid_missing:
            if on_status:
                await on_status(
                    f"❌ Preflight #{iteration}: `{_mid_missing}` no longer found in "
                    f"sandbox — refusing to push."
                )
            _lt_finish("failed", iteration, missing_tool=_mid_missing)
            return False, result.error_output, files_touched, iteration, _mid_missing

        # Convergence check: abort after 2 CONSECUTIVE same-error
        # iterations. The model often only fixes part of the issue on
        # attempt #1; one repeat is expected, two repeats means stuck.
        new_sig = _error_signature(result.error_output)
        if new_sig and new_sig == prev_error_sig and not _bfr.converging(current_error, result.error_output):
            same_error_streak += 1
            if same_error_streak >= 2:
                if on_status:
                    await on_status(
                        f"⚠️ Preflight #{iteration}: same error for "
                        f"{same_error_streak + 1} attempts in a row — "
                        f"self-heal genuinely stuck, stopping"
                    )
                _lt_finish("failed", iteration, halt="converged_same_error")
                return False, result.error_output, files_touched, iteration, ""
            if on_status:
                await on_status(
                    f"🔁 Preflight #{iteration}: same error as previous — "
                    f"giving the model one more attempt before giving up"
                )
        else:
            same_error_streak = 0
        _bfr.extend(iteration, current_error, result.error_output)
        prev_error_sig = new_sig
        current_error = result.error_output

    _lt_finish("failed", iteration, halt="iterations_exhausted")
    return False, current_error, files_touched, iteration, ""


def _bfe_rounds(max_iterations: int):
    from agent.ci.buildfix_errors import Rounds  # noqa: PLC0415
    return Rounds(max_iterations)


def _error_signature(text: str) -> str:
    """Normalize a build/test error for equality comparison between
    iterations. Strips timestamps, absolute paths under common repo
    roots, line numbers, and leading/trailing whitespace — so that
    "same root cause, different attempt" compares as equal while
    genuinely new errors still diff.

    Used by _verify_with_ratchet to detect non-convergent self-heal
    loops (CLAUDE.md Law #6 — fail loud rather than silently burning
    iterations).
    """
    if not text:
        return ""
    import re as _re
    s = text
    # Kill ISO timestamps + HH:MM:SS.mmm clock stamps
    s = _re.sub(r"\b\d{4}-\d{2}-\d{2}T?[\d:\.]+Z?\b", "<TS>", s)
    s = _re.sub(r"\b\d{2}:\d{2}:\d{2}(\.\d+)?\b", "<TS>", s)
    # Kill line/col numbers (:123:45)
    s = _re.sub(r":\d+:\d+", ":<L>:<C>", s)
    s = _re.sub(r":\d+\b", ":<L>", s)
    # Kill absolute paths under typical roots
    s = _re.sub(r"/workspaces/[^\s:]+/", "<WS>/", s)
    s = _re.sub(r"/tmp/[^\s:]+/", "<TMP>/", s)
    # Collapse whitespace
    s = _re.sub(r"\s+", " ", s).strip()
    # Only compare first 1200 chars — build tools pile on cascading
    # errors after the root cause; the beginning is the stable bit.
    return s[:1200]


async def _static_checks(cwd: str, *, build_cmd: str, base_branch: str, project_id: str, original_task: str,
                         max_iterations: int, on_status, spec_id: str, tenant_id: str) -> dict:
    """The repo's own static checks vs a baseline on the base commit; new errors go through the dedicated static-check
    repair (agent/ci/static_repair.py: the repo's auto-fixers, then up to SQ_STATIC_REPAIR_ROUNDS model rounds on the
    strongest configured coding model, within the request's cost cap). A repair that breaks the build is not clean.
    Never raises."""
    from agent.ci import static_checks as sc  # noqa: PLC0415
    from agent.ci import static_repair as sr  # noqa: PLC0415
    from observability.logging import get_logger  # noqa: PLC0415
    _sc_log = get_logger("squadcode.preflight")

    def _within_cap() -> bool:
        if not spec_id:
            return True
        from cost.meter import cap_status  # noqa: PLC0415
        return bool(cap_status(spec_id=spec_id, tenant_id=tenant_id).get("within_cap", True))

    async def _fixer(*, prep: dict, command: str, output: str, run_cmd):
        return await sr.repair(cwd=cwd, prep=prep, command=command, output=output, run_cmd=run_cmd,
                               budget_ok=_within_cap, on_status=on_status, original_task=original_task,
                               project_id=project_id, timeout=sc.timeout_s())

    from v2 import self_heal_commit as shc  # noqa: PLC0415
    before = shc.dirty(cwd)
    try:
        res = await sc.run(cwd, base_branch=base_branch, fixer=_fixer)
        # every edit made during the static checks — the repo's own fixer hooks (ruff --fix / ruff-format run by the
        # check itself), the auto-fix round and the model rounds — is a static-check fix; edits that were already
        # there (the build self-heal) keep the build wording (pytest #14853 run 5: the fixer-hook edits were missed)
        shc.mark_static(cwd, sorted(shc.dirty(cwd) - before))
        if res.get("static") == sc.CLEAN and (int(res.get("iterations") or 0) > 0 or res.get("rounds")) and build_cmd:
            import asyncio  # noqa: PLC0415

            from agent.ci.ratchet import run_local_test  # noqa: PLC0415
            b = await asyncio.get_running_loop().run_in_executor(None, lambda: run_local_test(cwd, build_cmd, 900))
            if not getattr(b, "passed", False):
                res.update(static=sc.RED, new=["the static-check repair broke the build"], new_count=1)
        _sc_log.info("preflight.static_checks", static=res.get("static"), tools=res.get("tools"),
                     new=res.get("new_count"), iters=res.get("iterations"), why=res.get("why"),
                     rounds=sc.rounds_text(res.get("rounds")), stopped=res.get("stopped"),
                     ignores=len(res.get("ignores") or []))
        if on_status and res.get("static") not in (sc.NONE, sc.OFF):
            await on_status(sc.summary(res))
        return res
    except Exception as e:  # noqa: BLE001
        _sc_log.warning("preflight.static_checks_crashed", error=f"{type(e).__name__}: {str(e)[:200]}")
        return {"static": sc.NOT_RUN, "why": f"internal error ({type(e).__name__})", "tools": ""}


def gate_line(name: str, status: str, text: str) -> str:
    """PURE. One verdict line: ✅ ran and passed · ❌ ran and failed · ⚠️ could not run (never a pass)."""
    mark = {"green": "✅", "clean": "✅", "red": "❌", "not_run": "⚠️", "unavailable": "⚠️"}.get(str(status or ""), "")
    if not mark:
        return ""
    body = str(text or "").strip()
    return f"{mark} {body}" if body else f"{mark} {name}: {status}"


async def _ready_gates(cwd: str, *, base_branch: str, project_id: str, spec_id: str, tenant_id: str,
                       build_cmd: str, on_status) -> dict:
    """The strict «ready» gate after a green build: the repo's own static checks (+ repair), its own test suite vs the
    base (+ repair), the request's items vs the diff (+ repair), a clean-environment install + import for a Python
    library (+ repair). A repair that changed files re-runs the checks before it so nothing is reported from a stale
    head. → {static: <static_checks.run dict>, tests: <repo_tests.run>, requirements: <requirements_coverage.run>,
    import: <pkg_import.run>, iterations, files_changed, lines}. Never raises."""
    import asyncio  # noqa: PLC0415

    from agent.ci import gate_repair as gr  # noqa: PLC0415
    from agent.ci import pkg_import as pi  # noqa: PLC0415
    from agent.ci import repo_tests as rt  # noqa: PLC0415
    from agent.ci import static_checks as sc  # noqa: PLC0415
    from observability.logging import get_logger  # noqa: PLC0415
    from v2 import requirements_coverage as rc  # noqa: PLC0415
    _gate_log = get_logger("squadcode.preflight")
    out: dict = {"static": {"static": "none", "tools": ""}, "tests": {"tests": "none"}, "requirements":
                 {"requirements": "none"}, "import": {"import": "none"}, "steps": {"steps": "none"},
                 "iterations": 0, "files_changed": [], "lines": []}

    def _within_cap() -> bool:
        if not spec_id:
            return True
        from cost.meter import cap_status  # noqa: PLC0415
        return bool(cap_status(spec_id=spec_id, tenant_id=tenant_id).get("within_cap", True))

    def _touch(files) -> None:
        for f in files or []:
            if f not in out["files_changed"]:
                out["files_changed"].append(f)

    request = ""
    try:
        from v2.spec import get_spec  # noqa: PLC0415
        request = rc.request_text(str((await asyncio.to_thread(get_spec, spec_id) or {}).get("user_message") or ""))
    except Exception as e:  # noqa: BLE001
        _gate_log.warning("preflight.request_text_unavailable", error=type(e).__name__)
    base_sha = await asyncio.to_thread(sc.merge_base, cwd, base_branch)

    def _fixer(kind: str):
        async def fx(*, problems=None, new=None, failures=None, details=None, recheck=None):
            items = list(problems or new or [k for k, _e in (failures or [])])
            det = dict(details or {k: e for k, e in (failures or [])})
            return await gr.repair_loop(cwd=cwd, base_sha=base_sha, kind=kind, problems=items, details=det,
                                        check=recheck, budget_ok=_within_cap, on_status=on_status,
                                        original_task=request, project_id=project_id)
        return fx

    # 1. static checks (own repair loop, agent/ci/static_repair.py)
    out["static"] = await _static_checks(cwd, build_cmd=build_cmd, base_branch=base_branch, project_id=project_id,
                                         original_task=request or "the requested change", max_iterations=3,
                                         on_status=on_status, spec_id=spec_id, tenant_id=tenant_id)
    _touch(out["static"].get("files_changed"))
    out["iterations"] += int(out["static"].get("iterations") or 0)
    # 2. the repo's own test suite vs the base commit
    out["tests"] = await rt.run(cwd, base_branch=base_branch, fixer=_fixer("tests"))
    _touch(out["tests"].get("files_changed"))
    out["iterations"] += len(out["tests"].get("rounds") or [])
    # 3. the request's items vs the diff
    gates = {"tests": out["tests"].get("tests"), "static": out["static"].get("static")}
    out["requirements"] = await rc.run(cwd, spec_id=spec_id, base_sha=base_sha, gates=gates,
                                       fixer=_fixer("requirements"))
    _touch(out["requirements"].get("files_changed"))
    out["iterations"] += len(out["requirements"].get("rounds") or [])
    if out["requirements"].get("files_changed"):        # the items repair edited code: the checks again, no repair
        out["static"] = {**await sc.run(cwd, base_branch=base_branch), "rounds": out["static"].get("rounds") or []}
        out["tests"] = {**await rt.run(cwd, base_branch=base_branch), "rounds": out["tests"].get("rounds") or []}
        out["tests"]["summary"] = rt.summary(out["tests"])
    # 4. a Python library imports in a clean environment with only its declared dependencies
    out["import"] = await pi.run(cwd, base_branch=base_branch, fixer=_fixer("import"))
    _touch(out["import"].get("files_changed"))
    out["iterations"] += len(out["import"].get("rounds") or [])
    if out["import"].get("files_changed"):
        out["static"] = {**await sc.run(cwd, base_branch=base_branch), "rounds": out["static"].get("rounds") or []}
    # 5. every plan step's «Done when» evidence is in the final change: a requested test file, the files it names,
    #    the commands it names ran and passed; a step that ended «not done» is not delivered (v2/step_evidence.py)
    from v2 import step_evidence as se  # noqa: PLC0415
    out["steps"] = await asyncio.to_thread(
        se.run, cwd, spec_id=spec_id, base_sha=base_sha,
        gates={"tests": out["tests"].get("tests"), "static": out["static"].get("static"),
               "test_command": out["tests"].get("command")})
    st = out["static"]
    out["lines"] = [x for x in (
        gate_line("static checks", str(st.get("static") or ""), sc.summary(st)),
        gate_line("repo tests", str(out["tests"].get("tests") or ""), str(out["tests"].get("summary") or "")),
        gate_line("requested items", str(out["requirements"].get("requirements") or ""),
                  str(out["requirements"].get("summary") or "")),
        gate_line("clean-environment import", str(out["import"].get("import") or ""),
                  str(out["import"].get("summary") or "")),
        gate_line("plan steps", str(out["steps"].get("steps") or ""), str(out["steps"].get("summary") or ""))) if x]
    if on_status:
        for ln in out["lines"]:
            try:
                await on_status(ln)
            except Exception as e:  # noqa: BLE001
                _gate_log.debug("preflight.gate_status_failed", error=type(e).__name__)
    return out


async def run_preflight(
    cwd: str,
    project: dict,
    project_id: str,
    original_task: str,
    on_status: Optional[Callable[[str], Awaitable[None]]] = None,
    max_iterations: int = 3,
    spec_id: str = "",         # forwarded to CodeBuild for traceability
    tenant_id: str = "",       # gates the codebuild_runner flag check
    todo_idx: Optional[int] = None,  # loop-trace key (None for per-project finalize build)
    base_branch: str = "",     # the PR's base: CI that never runs on it is no CI (ci_presence, fix #8a)
) -> PreflightResult:
    """
    Build + test locally before push. Self-heals up to max_iterations.

    Contract: **never raises**. Caller always gets a PreflightResult,
    either green (everything passed), red (build/test stayed red after
    self-heal), or red with `last_error = "preflight internal error: …"`
    if preflight itself crashed. This contract is what lets claude_runner
    call preflight without a blanket `try/except: pass` (Gap 6.1).
    """
    try:
        commands = detect_test_command(cwd, project or {})
        build_cmd = commands.get("build_cmd", "")
        # test_cmd is deliberately ignored — preflight is build-only.
        # See module docstring for the reason. Tests run in GitHub CI.

        if not build_cmd:
            if on_status:
                await on_status("ℹ️ Preflight: no build command detected — skipping")
            return PreflightResult(green=True, skipped=True)

        # Phase 1 — and only phase: build.
        ok, err, touched, iters, missing_tool = await _verify_with_ratchet(
            cwd=cwd, project_id=project_id, original_task=original_task,
            phase="build", command=build_cmd,
            max_iterations=max_iterations, on_status=on_status,
            spec_id=spec_id, tenant_id=tenant_id, todo_idx=todo_idx,
        )
        if not ok:
            return PreflightResult(
                green=False, iterations=iters,
                last_error=err, failed_command=build_cmd,
                files_changed=touched,
                setup_failure=bool(missing_tool),
                missing_tool=missing_tool,
            )

        if todo_idx is None and spec_id:          # the finalize / layer build: the strict «ready» gate
            g = await _ready_gates(cwd, base_branch=base_branch, project_id=project_id, spec_id=spec_id,
                                   tenant_id=tenant_id, build_cmd=build_cmd, on_status=on_status)
            for f in g["files_changed"]:
                if f not in touched:
                    touched.append(f)
            iters += int(g.get("iterations") or 0)
            from agent.ci import static_checks as _sc  # noqa: PLC0415
            _s, _rt, _rq, _im = g["static"], g["tests"], g["requirements"], g["import"]
            _st = g.get("steps") or {}
            tv = str(_rt.get("tests") or "none")
            return PreflightResult(
                green=True, iterations=iters, files_changed=touched,
                tests={"not_run": "unavailable", "off": "unavailable"}.get(tv, tv),
                test_error=str(_rt.get("why") or "")[:400] or "\n".join(
                    f"{i}: {str(d)[-300:]}" for i, d in list((_rt.get("details") or {}).items())[:4])[:2000],
                test_command=str(_rt.get("command") or ""),
                tests_summary=str(_rt.get("summary") or ""), tests_new=list(_rt.get("new") or [])[:40],
                static=str(_s.get("static") or "none"), static_summary=_sc.summary(_s),
                static_tools=str(_s.get("tools") or ""), static_chat=_sc.chat_line(_s),
                requirements=str(_rq.get("requirements") or "none"),
                requirements_summary=str(_rq.get("summary") or ""),
                requirements_missing=[str(m.get("text") or "")[:200] for m in _rq.get("missing") or []][:20],
                pkg_import=str(_im.get("import") or "none"), pkg_import_summary=str(_im.get("summary") or ""),
                steps=str(_st.get("steps") or "none"), steps_summary=str(_st.get("summary") or ""),
                steps_missing=[f"step {m.get('step')} «{str(m.get('title') or '')[:80]}»: {m.get('why')}"[:300]
                               for m in _st.get("missing") or []][:12],
                gate_lines=list(g.get("lines") or []),
            )
        return PreflightResult(green=True, iterations=iters, files_changed=touched)
    except Exception as _exc:
        # Preflight's own bug shouldn't crash the executor. Report as a
        # red preflight with the error — caller (option A) pushes
        # anyway, and humans see the internal error in Slack instead
        # of a silently-bypassed preflight.
        import traceback
        _tb = traceback.format_exc()[:2000]
        print(f"[preflight] internal error: {_exc}\n{_tb}", flush=True)
        if on_status:
            try:
                await on_status(
                    f"⚠️ Preflight crashed ({type(_exc).__name__}: {str(_exc)[:200]}) — "
                    f"proceeding with push; remote CI will verify."
                )
            except Exception:
                pass
        return PreflightResult(
            green=False,
            iterations=0,
            last_error=f"preflight internal error: {type(_exc).__name__}: {_exc}",
            failed_command="(preflight crashed)",
        )
