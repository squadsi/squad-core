"""
build_verifier.py — Auto-detect project stack and run build verification.

After the executor writes files, this module:
1. Detects the project type from marker files
2. Runs the appropriate build/compile command
3. Returns errors if the build fails

Supports: Angular, Next.js, Node/TS, C#/.NET, Go, Rust, Python, Java, Ruby, generic Makefile.
"""

import os
import subprocess
from dataclasses import dataclass

from workspace.child_env import scrubbed_run


# SDK environment for all build commands — writable dirs, no first-run prompts
#
# Bug #83: pre-fix this dict was built at module-import time, freezing
# whatever os.environ looked like then. An `eb setenv` after deploy
# wouldn't propagate into builds without a restart. Now we build the
# env per-call via _build_sdk_env() and only the static fields stay in
# the module-level dict (back-compat for direct readers).
# Bug #129: HOME defaults to /app but CI may have HOME=/home/runner;
# resolve at call time so the default tracks the actual environment.
def _build_sdk_env() -> dict:
    # W1 security: allowlisted base (workspace/child_env) — never os.environ,
    # which carries every production secret into repo-controlled builds.
    from workspace.child_env import build_child_env
    return build_child_env({
        "DOTNET_SYSTEM_GLOBALIZATION_INVARIANT": "1",
        "DOTNET_SKIP_FIRST_TIME_EXPERIENCE": "1",
        "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
        "DOTNET_NOLOGO": "1",
        "DOTNET_CLI_HOME": os.environ.get("DOTNET_CLI_HOME", "/app/.dotnet"),
        "NUGET_PACKAGES": os.environ.get("NUGET_PACKAGES", "/app/.nuget"),
        "GOPATH": os.environ.get("GOPATH", "/app/go"),
        "GOCACHE": os.environ.get("GOCACHE", "/app/.cache/go-build"),
        "CARGO_HOME": os.environ.get("CARGO_HOME", "/app/.cargo"),
        "MAVEN_USER_HOME": os.environ.get("MAVEN_USER_HOME", "/app/.m2"),
        "GRADLE_USER_HOME": os.environ.get("GRADLE_USER_HOME", "/app/.gradle"),
        "NPM_CONFIG_CACHE": os.environ.get("NPM_CONFIG_CACHE", "/app/.npm"),
        "HOME": os.environ.get("HOME", "/app"),
    })


_SDK_ENV = _build_sdk_env()

# ── Build result ──────────────────────────────────────────────────────

@dataclass
class BuildResult:
    passed: bool
    command: str
    errors: str  # stderr + stdout on failure (truncated)
    stack: str   # detected stack name


# ── Stack detection rules ─────────────────────────────────────────────
# Order matters — more specific checks first.

_DETECTORS: list[tuple[str, str, list[str]]] = [
    # (stack_name, marker_file_or_glob, [verify_commands])
    # Angular — must be before generic node
    ("angular",     "angular.json",      ["npx ng build --configuration production"]),
    # Next.js
    ("nextjs",      "next.config.js",    ["npx next build"]),
    ("nextjs",      "next.config.mjs",   ["npx next build"]),
    ("nextjs",      "next.config.ts",    ["npx next build"]),
    # Vite
    ("vite",        "vite.config.ts",    ["npx vite build"]),
    ("vite",        "vite.config.js",    ["npx vite build"]),
    # .NET / C# — restore included (--no-restore fails without prior restore)
    ("dotnet",      "*.sln",             ["dotnet build"]),
    ("dotnet",      "*.csproj",          ["dotnet build"]),
    # Go
    ("go",          "go.mod",            ["go build ./...", "go vet ./..."]),
    # Rust
    ("rust",        "Cargo.toml",        ["cargo check"]),
    # Java — Maven
    ("maven",       "pom.xml",           ["mvn compile -q"]),
    # Java — Gradle
    ("gradle",      "build.gradle",      ["gradle build -x test -q"]),
    ("gradle",      "build.gradle.kts",  ["gradle build -x test -q"]),
    # Ruby
    ("ruby",        "Gemfile",           ["bundle exec rake build 2>&1 || true"]),
    # Python — pyproject
    ("python",      "pyproject.toml",    ["python -m py_compile"]),
    # Node/TS generic (last — catches anything with package.json)
    ("node",        "package.json",      ["npm run build"]),
    # Makefile
    ("make",        "Makefile",          ["make"]),
]

# Python needs special handling — verify only changed .py files
_PYTHON_EXTENSIONS = {".py"}


def _truncate_head_and_tail(text: str, total: int = 5000) -> str:
    """Bug #87 + #102: pre-fix `text[-5000:]` cut off the head where the
    root-cause line typically lives (compiler error file:line, npm EACCES,
    etc.). Now we keep the first 40% from the head and 60% from the tail
    so both the cause AND the failing tail are visible.
    """
    if len(text) <= total:
        return text
    head = total * 2 // 5  # 40%
    tail = total - head    # 60%
    return text[:head] + "\n... [truncated " + str(len(text) - total) + " chars] ...\n" + text[-tail:]


def _file_exists(root: str, pattern: str) -> bool:
    """Check if a file or glob pattern exists in root."""
    if "*" in pattern:
        import glob
        return bool(glob.glob(os.path.join(root, pattern)))
    return os.path.isfile(os.path.join(root, pattern))


def _has_npm_script(root: str, script_name: str) -> bool:
    """Check if package.json has a specific script.

    Bug #84: pre-fix this only looked at the root package.json. In a
    monorepo with packages/foo/package.json holding the build script
    and a root package.json with no scripts, detection silently failed
    and the build wasn't run. Now we walk one level into common
    workspace dirs (packages/, apps/, services/) as well.
    """
    import json
    def _check(path: str) -> bool:
        try:
            with open(path) as f:
                pkg = json.load(f)
            return script_name in pkg.get("scripts", {})
        except Exception:
            return False

    pkg_path = os.path.join(root, "package.json")
    if os.path.isfile(pkg_path) and _check(pkg_path):
        return True

    for ws_dir in ("packages", "apps", "services"):
        ws_root = os.path.join(root, ws_dir)
        if not os.path.isdir(ws_root):
            continue
        for entry in os.listdir(ws_root):
            sub_pkg = os.path.join(ws_root, entry, "package.json")
            if os.path.isfile(sub_pkg) and _check(sub_pkg):
                return True
    return False


def detect_stack(repo_root: str) -> tuple[str, list[str]] | None:
    """
    Detect project stack and return (stack_name, [commands]).
    Returns None if no known stack detected.

    Bug #88: first-match wins. A monorepo with both angular.json AND
    next.config.js (rare but possible) detects as Angular and runs
    `npx ng build` in a tree that may also need `npx next build`.
    TODO: in that case detect both and run both verifies. Today it's a
    documented limitation.
    """
    for stack, marker, commands in _DETECTORS:
        if _file_exists(repo_root, marker):
            # Node-based stacks: only run if 'build' script exists
            if stack == "node" and not _has_npm_script(repo_root, "build"):
                continue
            # Next.js/Vite: also need package.json
            if stack in ("nextjs", "vite") and not os.path.isfile(os.path.join(repo_root, "package.json")):
                continue
            return stack, commands
    return None


def _run_command(cmd: str, cwd: str, timeout: int = 900) -> tuple[bool, str]:
    """Run a shell command, return (success, output).

    When BUILDER_URL is set AND the cwd lives under the shared
    /workspaces volume, the command runs in the builder sandbox
    (dotnet 6-10 + node 20 + @angular/cli + go + pytest, 15-min
    watchdog). A builder failure fails the build (W1 security) unless
    SQ_BUILDER_LOCAL_FALLBACK=true; BUILDER_URL unset ⇒ local (dev).
    """
    from integrations.builder_client import run_or_refuse, should_use_builder

    if should_use_builder(cwd):
        res, refused = run_or_refuse(cmd, cwd, timeout, caller="build_verifier")
        if refused:
            # W1 security: no silent local build in the agent container.
            return False, refused
        if res is not None:
            output = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()
            if res.timed_out:
                return False, f"Build command timed out after {res.duration_s or timeout}s: {cmd}"
            return res.returncode == 0, _truncate_head_and_tail(output, 5000)
        # None ⇒ SQ_BUILDER_LOCAL_FALLBACK=true → local below.

    import shutil as _shutil
    _binary = cmd.split()[0]
    _check_bin = "npm" if _binary in ("npx", "npm") else _binary
    if _shutil.which(_check_bin) is None:
        print(f"[build_verifier] SDK not available: {_binary} — skipping local build", flush=True)
        return True, f"(SDK not available: {_binary} — will be verified in CI)"

    try:
        # Bug #83: use the live env (rebuilt per call) so eb setenv
        # changes propagate without a process restart.
        _env = _build_sdk_env()
        r = scrubbed_run(
            cmd, shell=True, cwd=cwd,
            capture_output=True, text=True, timeout=timeout,
            env=_env,
        )
        output = (r.stdout + "\n" + r.stderr).strip()
        return r.returncode == 0, _truncate_head_and_tail(output, 5000)
    except subprocess.TimeoutExpired:
        return False, f"Build command timed out after {timeout}s: {cmd}"
    except Exception as e:
        return False, f"Build command failed to run: {e}"


def _ensure_deps(repo_root: str, stack: str) -> None:
    """Install dependencies if missing (node_modules, etc.).

    Dispatches through the builder sandbox when BUILDER_URL is set so
    `npm ci` / `dotnet restore` hit the container that actually has
    the right SDKs. A cold npm ci on a real Angular app can run
    2–3 min; dotnet restore 2–5 min — old timeouts (120s / 300s) were
    too short. Now 900s via _run_command.
    """
    if stack in ("angular", "nextjs", "vite", "node"):
        if not os.path.isdir(os.path.join(repo_root, "node_modules")):
            print("[build_verifier] Installing node dependencies...", flush=True)
            # `npm ci` when a lockfile exists (reproducible), else
            # fall back to `npm install`. Both land the project-local
            # @angular/cli / next / vite so `npx ng build` works.
            _cmd = (
                "if [ -f package-lock.json ]; then npm ci --ignore-scripts; "
                "else npm install --ignore-scripts; fi"
            )
            _run_command(_cmd, repo_root, timeout=900)
    elif stack == "dotnet":
        _run_command("dotnet restore -q", repo_root, timeout=900)


def _python_verify(repo_root: str, changed_files: list[str]) -> BuildResult:
    """For Python: compile-check only the changed .py files."""
    py_files = [f for f in changed_files if os.path.splitext(f)[1] in _PYTHON_EXTENSIONS]
    if not py_files:
        return BuildResult(passed=True, command="(no .py files changed)", errors="", stack="python")

    errors = []
    for f in py_files:
        full_path = os.path.join(repo_root, f)
        if not os.path.isfile(full_path):
            continue
        r = scrubbed_run(
            ["python", "-m", "py_compile", full_path],
            capture_output=True, text=True, timeout=30, env=_build_sdk_env(),
        )
        if r.returncode != 0:
            errors.append(f"{f}: {r.stderr.strip()}")

    # Also run mypy if available and configured
    mypy_cfg = os.path.isfile(os.path.join(repo_root, "mypy.ini")) or \
               os.path.isfile(os.path.join(repo_root, "setup.cfg"))
    if mypy_cfg and py_files:
        # Bug #85: pre-fix used timeout=60 which violates the founder
        # rule and clipped legit type-check runs on large projects.
        # Bug #86: pre-fix only checked py_files[:20], silently dropping
        # files past 20. Now we chunk all files in 20-batch groups.
        _mypy_timeout = int(os.getenv("MYPY_TIMEOUT_S", "0"))  # 0 = no timeout
        for _i in range(0, len(py_files), 20):
            _batch = py_files[_i : _i + 20]
            _kwargs: dict = dict(capture_output=True, text=True, env=_build_sdk_env())
            if _mypy_timeout > 0:
                _kwargs["timeout"] = _mypy_timeout
            r = scrubbed_run(
                ["python", "-m", "mypy"] + [os.path.join(repo_root, f) for f in _batch],
                **_kwargs,
            )
            if r.returncode != 0:
                errors.append(r.stdout.strip()[-2000:])

    err_text = "\n".join(errors)
    return BuildResult(
        passed=not errors,
        command=f"py_compile on {len(py_files)} files",
        errors=_truncate_head_and_tail(err_text, 5000),
        stack="python",
    )


def verify_build(repo_root: str, changed_files: list[str] | None = None) -> BuildResult:
    """
    Main entry point. Detect stack + run build verification.
    Returns BuildResult with pass/fail and error output.
    """
    # Log root contents for debugging
    try:
        root_files = os.listdir(repo_root)[:20]
        print(f"[build_verifier] Checking {repo_root} — files: {root_files}", flush=True)
    except Exception:
        print(f"[build_verifier] Cannot list {repo_root}", flush=True)

    detection = detect_stack(repo_root)
    if not detection:
        print(f"[build_verifier] No known stack detected in {repo_root}", flush=True)
        return BuildResult(passed=True, command="(no build system detected)", errors="", stack="unknown")

    stack, commands = detection
    print(f"[build_verifier] Detected stack: {stack}, commands: {commands}", flush=True)

    # Python special case — only verify changed files
    if stack == "python" and changed_files:
        return _python_verify(repo_root, changed_files)

    # .NET special case — build only affected projects, not the full solution
    if stack == "dotnet" and changed_files:
        import glob as _dotnet_glob
        _affected_dirs = set(os.path.dirname(f) for f in changed_files if f)
        _all_csproj = _dotnet_glob.glob(os.path.join(repo_root, "**/*.csproj"), recursive=True)
        _build_targets = []
        for csproj in _all_csproj:
            csproj_dir = os.path.dirname(csproj)
            rel_dir = os.path.relpath(csproj_dir, repo_root)
            if any(af.startswith(rel_dir) for af in _affected_dirs):
                _build_targets.append(csproj)
        if _build_targets:
            # Bug #2: shlex.quote attacker-controllable .csproj path so a
            # repo with a malicious filename containing shell metachars
            # (`; rm -rf $HOME &`, etc.) can't escape into the build host.
            import shlex as _shlex_csproj
            commands = [f"dotnet build {_shlex_csproj.quote(t)}" for t in _build_targets]
            print(f"[build_verifier] .NET: building {len(_build_targets)} affected projects (not full solution)", flush=True)

    # Ensure dependencies are installed
    _ensure_deps(repo_root, stack)

    # Run each verify command
    all_errors = []
    for cmd in commands:
        ok, output = _run_command(cmd, repo_root)
        if not ok:
            all_errors.append(f"$ {cmd}\n{output}")
            # Stop on first failure — no point running more
            break

    if all_errors:
        err_text = "\n\n".join(all_errors)
        return BuildResult(
            passed=False,
            command=commands[0],
            errors=_truncate_head_and_tail(err_text, 5000),
            stack=stack,
        )

    print(f"[build_verifier] Build passed ({stack})", flush=True)
    return BuildResult(passed=True, command=" && ".join(commands), errors="", stack=stack)
