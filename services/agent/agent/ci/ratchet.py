"""
agent/ci/ratchet.py — Autonomous Fix Ratchet Engine

Inspired by Karpathy's autoresearch pattern:
  modify → test locally → pass? keep : revert → repeat

The ratchet ensures we ONLY push code that passes local tests.
No more blind push-and-pray. No more 10-minute CI wait per attempt.

Flow:
  1. CI fails after PR push
  2. Read CI failure logs
  3. Ratchet loop:
     a. Agent reads error, modifies code
     b. Run test/build LOCALLY (5-30 seconds)
     c. Pass? → commit + push. Done.
     d. Fail? → feed LOCAL error back to agent → goto (a)
     e. Max iterations reached? → give up with detailed report
  4. After successful local test → push → CI runs (should pass now)

Key insight: Local test iteration is 10-100x faster than CI iteration.
A 3-attempt CI cascade takes 30 minutes. A 10-attempt ratchet takes 3 minutes.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional

from workspace.safe_subprocess import safe_run


async def _inline_fix(cwd: str, fix_task: str, project_id: str, *, model_override: Optional[tuple] = None,
                      system: str = "", max_rounds: int = 15, cost_stage: str = "preflight_ratchet") -> list[str]:
    """
    Lightweight agent that edits files DIRECTLY in cwd (no tmpdir).
    Uses LiteLLM with the same tools as claude_runner but operates in-place.
    Returns list of changed file paths, or empty list on failure.
    model_override = (litellm model, provider id) — the static-check repair's own model (agent/ci/static_repair.py);
    system / max_rounds / cost_stage let that caller give its own instructions, tool-round budget and cost bucket.
    """
    try:
        import litellm
        litellm.suppress_debug_info = True
    except ImportError:
        print("[ratchet] litellm not available, falling back to empty", flush=True)
        return []

    from claude_runner import (
        TOOLS,
        _convert_tools_to_openai,
        _exec_tool,
        _get_litellm_model,
        _glm_kwargs,
        _new_build_context,
        _safe_temperature,
    )

    model, provider = model_override if model_override and model_override[0] else _get_litellm_model("execution")

    _litellm_tools = _convert_tools_to_openai(TOOLS)
    messages = [
        {"role": "system", "content": system or f"You are fixing code in {cwd}. Edit ONLY the files needed to fix the error. No git operations."},
        {"role": "user", "content": fix_task},
    ]
    _bctx = _new_build_context()
    changed_files = set()

    # Stall detection per LLM round. A single completion should finish
    # in under a minute on healthy providers; if it hangs past the
    # stall window the provider is dead/rate-limited and we should
    # bail so the ratchet iteration can fail cleanly instead of
    # hanging until the 6-hour recovery sweep fires.
    import os as _sg_os

    from agent.stall_guard import StalledError, StallMonitor, run_with_stall_guard
    try:
        _stall_window = float(_sg_os.getenv("RATCHET_STALL_SECONDS", "180"))
    except (TypeError, ValueError):
        _stall_window = 180.0

    for _round in range(max(1, int(max_rounds or 15))):
        _monitor = StallMonitor(
            stall_seconds=_stall_window,
            label=f"ratchet_fix[{project_id[:8]}]",
        )
        _monitor.tick()  # arm the window on call start

        # ── 2026-05-25 explicit-charge (Option B) ──
        from claude_runner import model_out_limit
        from cost.explicit_charge import (  # noqa: PLC0415
            charge_completion,
            mark_skip_hook_charge,
        )
        _rat_kwargs = {
            "model": model,
            "max_tokens": model_out_limit(model),
            # Kimi K2 thinking variants 400 on temperature != 1.0;
            # _safe_temperature pins kimi-k2* to 1.0, others to 0.
            "temperature": _safe_temperature(model, 0),
            "tools": _litellm_tools,
            "messages": list(messages),
        }
        # pytest #14853 run 3: a direct (openai_compatible) provider needs its api_base + api_key from the registry —
        # without them every self-heal round died on «You didn't provide an API key» and nothing was repaired
        _rat_kwargs.update(_glm_kwargs(model, provider, "execution"))
        mark_skip_hook_charge(_rat_kwargs)
        import time as _t_rat  # noqa: PLC0415

        async def _call(_kw=_rat_kwargs):
            # 2026-05-17: scope the cost row's stage to 'preflight_ratchet'
            # so ratchet fix-attempt LLM calls are visible in admin cost
            # views (previously fell under 'unknown' bucket).
            from cost import context as _cost_ctx
            with _cost_ctx.scope(stage=cost_stage or "preflight_ratchet"):
                # asyncio.to_thread — propagates contextvars to the
                # worker thread (run_in_executor drops them).
                return await asyncio.to_thread(
                    litellm.completion, **_kw,
                )

        try:
            _t0_rat = _t_rat.perf_counter()
            resp = await run_with_stall_guard(
                _call(),
                _monitor,
                check_interval_seconds=15.0,
            )
            # pytest #14853 run 4: the explicit charge ran OUTSIDE the stage scope → the static-repair row had no stage
            from cost import context as _cost_ctx_ch  # noqa: PLC0415
            with _cost_ctx_ch.scope(stage=cost_stage or "preflight_ratchet"):
                charge_completion(
                    kwargs=_rat_kwargs,
                    resp=resp,
                    latency_ms=int((_t_rat.perf_counter() - _t0_rat) * 1000),
                )
        except StalledError as _stall:
            # LLM hung — log and break; caller (run_ratchet) treats this
            # iteration as "agent made no changes" and moves to the next.
            print(f"[ratchet/inline] {_stall}", flush=True)
            break
        except Exception as e:
            print(f"[ratchet/inline] LLM error: {e}", flush=True)
            break

        choice = resp.choices[0] if resp.choices else None
        if not choice:
            break

        msg = choice.message
        tool_calls = msg.tool_calls or []

        if choice.finish_reason == "stop" or not tool_calls:
            break

        messages.append(msg.model_dump())
        for tc in tool_calls:
            fn = tc.function
            try:
                args = json.loads(fn.arguments) if fn.arguments else {}
            except Exception:
                args = {}

            # OFF the event loop (2026-10-31 incident, es84): `bash` can run a
            # `dotnet build` in the builder for minutes; a sync call here froze
            # the worker loop past the 240s deadman -> worker killed mid-finalize
            # -> lease takeover -> "finalize lock held" -> the step stalled.
            result = await asyncio.to_thread(_exec_tool, fn.name, args, cwd, _bctx)

            if fn.name == "write_file" and "updated" in result:
                changed_files.add(args.get("path", ""))

            messages.append({
                "role": "tool",
                "tool_call_id": tc.id,
                "content": result[:3000],
            })

    # Check git status for actual changes
    status = safe_run(
        ["git", "status", "--porcelain"], cwd=cwd, deadline_seconds=120,
    )
    if status.ok:
        git_changed = [l[3:].strip() for l in status.stdout.splitlines() if l.strip()]
        return git_changed or list(changed_files)
    return list(changed_files)


@dataclass
class RatchetResult:
    """Result of a ratchet run."""
    success: bool
    iterations: int
    files_changed: list[str] = field(default_factory=list)
    commit_sha: str = ""
    message: str = ""
    history: list[dict] = field(default_factory=list)  # [{iteration, action, test_result, kept}]


@dataclass
class LocalTestResult:
    """Result of running a local test/build."""
    passed: bool
    error_output: str = ""
    command: str = ""
    duration_seconds: float = 0


def detect_test_command(cwd: str, project: dict = None) -> dict:
    """
    Auto-detect test and build commands from the repo.
    Returns: {"build_cmd": str, "test_cmd": str, "framework": str}

    Detection order:
    1. Project CLAUDE.md (vibe file — already has detected commands)
    2. File-based detection (package.json, .csproj, pytest.ini, etc.)
    """
    result = {"build_cmd": "", "test_cmd": "", "framework": "unknown"}

    # 1. Try to read from CLAUDE.md (vibe generator already detected these)
    claude_md = os.path.join(cwd, "CLAUDE.md")
    if os.path.exists(claude_md):
        try:
            with open(claude_md) as f:
                content = f.read()
            # Parse: | **Build** | `dotnet build -v q` |
            build_match = re.search(r'\*\*Build\*\*\s*\|\s*`([^`]+)`', content)
            test_match = re.search(r'\*\*Run tests?\*\*\s*\|\s*`([^`]+)`', content)
            if build_match:
                result["build_cmd"] = build_match.group(1)
            if test_match:
                result["test_cmd"] = test_match.group(1)
            # A STALE vibe file can still carry `dotnet test … --no-build` (the
            # exec_vibe_store materializes CLAUDE.md at the checkout root, and
            # this branch returns EARLY — so on the founder/Example tenant the
            # file-based fix below is bypassed until the project reindexes).
            # Strip it here too so a fresh red→green test actually compiles
            # (2026-08-16, fable).
            if "dotnet test" in result["test_cmd"] and "--no-build" in result["test_cmd"]:
                result["test_cmd"] = re.sub(
                    r"\s*--no-build\b", "", result["test_cmd"]).strip()
            if result["build_cmd"] or result["test_cmd"]:
                return result
        except Exception:
            pass

    # 2. File-based detection
    files = set(os.listdir(cwd))

    # .NET
    csproj_files = [f for f in files if f.endswith(".csproj") or f.endswith(".sln")]
    if csproj_files:
        target = csproj_files[0]
        result["framework"] = "dotnet"
        result["build_cmd"] = f"dotnet build {target} -v q"
        # NO `--no-build`: this test_cmd is run STANDALONE (red→green verifier
        # writes a fresh test then runs it; ratchet loop runs it directly) with no
        # preceding build, so `--no-build` used stale output that never contained
        # the generated test → red→green could never go red/green → every dotnet
        # spec shipped `completed_unverified` (2026-08-16, Example/v1API). Let
        # `dotnet test` build the current code (incl. the generated test) first.
        result["test_cmd"] = f"dotnet test {target} -v q"
        return result

    # Node.js
    if "package.json" in files:
        result["framework"] = "node"
        use_yarn = "yarn.lock" in files
        use_pnpm = "pnpm-lock.yaml" in files
        pkg_mgr = "pnpm" if use_pnpm else ("yarn" if use_yarn else "npm")

        # Read package.json for scripts
        try:
            import json
            with open(os.path.join(cwd, "package.json")) as f:
                pkg = json.load(f)
            scripts = pkg.get("scripts", {})
            if "build" in scripts:
                result["build_cmd"] = f"{pkg_mgr} run build"
            if "test" in scripts:
                result["test_cmd"] = f"{pkg_mgr} test"
            elif "test:ci" in scripts:
                result["test_cmd"] = f"{pkg_mgr} run test:ci"
        except Exception:
            result["build_cmd"] = f"{pkg_mgr} run build"
        return result

    # Django — keyed on manage.py, BEFORE generic Python. Sets a
    # build_cmd (`manage.py check`), which is the field preflight
    # actually runs — test_cmd is deliberately ignored there. Without a
    # build_cmd, preflight skips verification entirely (green+skipped),
    # so a Django app shipped with ZERO startup verification.
    #
    # `manage.py check` boots Django (django.setup() → AppConfig.ready())
    # and is the cheapest check that exercises app startup. 2026-06-25
    # incident (Acme/v2 PR #16): an agent edit re-enabled a
    # get_allowed_hosts() DB query in ready(); nothing in the SquadCode
    # flow booted the app, the spec shipped "complete", and the
    # customer's own CI caught `TypeError` at django.setup().
    # `manage.py check` here catches that class pre-PR.
    if "manage.py" in files:
        result["framework"] = "django"
        result["build_cmd"] = "python manage.py check"
        if "pytest.ini" in files or "conftest.py" in files or os.path.exists(os.path.join(cwd, "tests")):
            result["test_cmd"] = "pytest -x -q"
        else:
            result["test_cmd"] = "python manage.py test"
        return result

    # Python
    if "pyproject.toml" in files or "setup.py" in files or "requirements.txt" in files:
        result["framework"] = "python"
        # build_cmd: import-check the package so preflight (build-only)
        # catches import-time crashes, not just pytest. Compiles every
        # tracked .py to bytecode — syntax + obvious import errors —
        # without needing a test suite. Pre-fix Python set no build_cmd,
        # so preflight skipped it entirely.
        result["build_cmd"] = (
            "python -m compileall -q "
            "$(git ls-files '*.py' 2>/dev/null || echo .)"
        )
        if "pytest.ini" in files or "conftest.py" in files:
            result["test_cmd"] = "pytest -x -q"
        elif os.path.exists(os.path.join(cwd, "tests")):
            result["test_cmd"] = "pytest -x -q"
        else:
            result["test_cmd"] = "python -m pytest -x -q"
        return result

    # Plain Python (bare *.py, no packaging file): byte-compile the tracked files
    # as the build; root/any test_*.py runs under pytest (or unittest). Before
    # this a plain-Python repo was never verified (first live PR, 2026-12-21).
    from agent.ci import plain_python  # noqa: PLC0415
    _plain = plain_python.detect(cwd)
    if _plain:
        result.update(_plain)
        return result

    return result


def run_local_test(cwd: str, command: str, timeout: Optional[int] = None) -> LocalTestResult:
    """
    Run a test/build command and return the result. Synchronous — call
    from run_in_executor.

    Routes through the builder sandbox (`BUILDER_URL`) when the cwd is
    on the shared `/workspaces` volume — the builder container has the
    SDK toolchain pre-installed (`@angular/cli`, `dotnet`, `pnpm`, etc.)
    while the agent container only has Python. Running `ng build` or
    `dotnet build` inside the agent produces `ng: not found` /
    `dotnet: not found` and preflight fails with a fake "setup failure"
    (2026-04-22: observed on Studyportal PR #30 — `ng: not found`
    caused preflight to refuse the push even though the builder image
    DID have Angular CLI installed; the call was just hitting the
    wrong container).

    Runs locally (allowlisted env) when BUILDER_URL is unset (dev mode)
    or when the cwd is outside the shared volume (e.g., a host-path
    tmpdir in single-container dev). A builder FAILURE fails the step
    (W1 security) unless SQ_BUILDER_LOCAL_FALLBACK=true.

    `timeout` is a watchdog deadline. Defaults to 15 min for local
    path (deadlock breaker), forwarded as-is to builder.
    """
    if not command:
        return LocalTestResult(passed=True, command="(no test command)")

    from integrations.builder_client import run_or_refuse, should_use_builder

    if should_use_builder(cwd):
        _builder_timeout = timeout if timeout else 900
        res, refused = run_or_refuse(command, cwd, _builder_timeout, caller="ratchet.run_local_test")
        if refused:
            # W1 security: never silently run the repo's build/test locally
            # (agent container = production secrets). Fail the step loudly.
            return LocalTestResult(
                passed=False, error_output=refused, command=command, duration_seconds=0.0,
            )
        if res is not None:
            _err = ""
            if not res.ok:
                _err = (res.stderr or res.stdout)[-2000:]
                if res.timed_out:
                    _err = f"[builder] command timed out after {_builder_timeout}s\n{_err}"
            return LocalTestResult(
                passed=res.ok, error_output=_err,
                command=command, duration_seconds=round(res.duration_s, 1),
            )
        # None ⇒ SQ_BUILDER_LOCAL_FALLBACK=true → local below (logged + metered).

    # Local run in the agent container (allowlisted env via safe_run). Used
    # in dev / single-container mode, or when the operator explicitly set
    # SQ_BUILDER_LOCAL_FALLBACK=true. If the agent container lacks the
    # SDK (`ng`, `dotnet`, etc.) the preflight's `_detect_missing_tool`
    # will still correctly classify this as a setup_failure and
    # refuse to push — that's the intended behavior.
    r = safe_run(
        command, cwd=cwd, shell=True, deadline_seconds=timeout,
    )
    passed = r.ok
    error = ""
    if not passed:
        error = (r.stderr or r.stdout or r.error or "")[-2000:]
        if r.watchdog_fired:
            error = f"[watchdog] test command deadlocked (killed by safe_run)\n{error}"

    return LocalTestResult(
        passed=passed, error_output=error,
        command=command, duration_seconds=round(r.duration_seconds, 1),
    )


async def run_ratchet(
    repo_full: str,
    branch: str,
    cwd: str,
    project_id: str,
    project: dict,
    phone: str,
    session_id: str,
    failure_logs: str,
    original_task: str,
    github_token: str,
    max_iterations: int = 8,
    on_status: Optional[Callable[[str], Awaitable[None]]] = None,
) -> RatchetResult:
    """
    Ratchet loop: modify → local test → pass? push : try again.

    Unlike the old CI cascade (push → wait 10min → read failure → push again),
    the ratchet tests LOCALLY in seconds. Only pushes when tests pass.
    """
    # Detect test/build commands
    commands = detect_test_command(cwd, project)
    test_cmd = commands["test_cmd"]
    build_cmd = commands["build_cmd"]

    # Use build if no test command (at minimum, code should compile)
    verify_cmd = test_cmd or build_cmd
    if not verify_cmd:
        print(f"[ratchet] No test/build command detected for {project.get('name', project_id)}", flush=True)
        # Fall back to old-style blind fix
        from agent.ci.ci_autofix import attempt_ci_fix
        fix_result = await attempt_ci_fix(
            repo_full=repo_full, branch=branch,
            project_id=project_id, project=project,
            phone=phone, session_id=session_id,
            failure_logs=failure_logs, original_task=original_task,
            github_token=github_token, attempt=1,
        )
        return RatchetResult(
            success=fix_result.get("ok", False),
            iterations=1,
            files_changed=fix_result.get("files_changed", []),
            commit_sha=fix_result.get("commit_sha", ""),
            message=fix_result.get("message", ""),
        )

    if on_status:
        await on_status(f"🔧 Ratchet: detected `{verify_cmd}` — testing locally before push")

    print(f"[ratchet] Starting ratchet loop: verify=`{verify_cmd}`, max={max_iterations}", flush=True)

    # ── Pre-ratchet: detect unfixable-by-code errors ──
    # ERESOLVE = npm peer dependency conflict. No code change fixes it.
    # The fix is .npmrc with legacy-peer-deps=true.
    if "ERESOLVE" in failure_logs and "peer" in failure_logs.lower():
        _npmrc_path = os.path.join(cwd, ".npmrc")
        _npmrc_existed = os.path.exists(_npmrc_path)
        _has_legacy = False
        if _npmrc_existed:
            _existing = open(_npmrc_path).read()
            _has_legacy = "legacy-peer-deps" in _existing
        if not _has_legacy:
            with open(_npmrc_path, "a") as f:
                f.write("\nlegacy-peer-deps=true\n")
            print("[ratchet] ERESOLVE detected — added legacy-peer-deps=true to .npmrc", flush=True)
            if on_status:
                await on_status("🔧 Ratchet: detected npm peer dep conflict — adding .npmrc fix")

    history = []
    current_error = failure_logs

    for iteration in range(1, max_iterations + 1):
        print(f"[ratchet] Iteration {iteration}/{max_iterations}", flush=True)

        if on_status:
            await on_status(f"🔧 Ratchet #{iteration}: fixing based on error...")

        # Build fix task — include previous attempt results if any
        _prev_context = ""
        if len(history) > 0:
            last = history[-1]
            _prev_context = (
                f"\n\n## Previous Fix Attempt (FAILED — do NOT repeat)\n"
                f"What you tried: {last.get('description', 'unknown')}\n"
                f"Result: {last.get('error', 'unknown')}\n"
                f"Try a DIFFERENT approach.\n"
            )

        fix_task = (
            f"## CI Failure — Ratchet Fix (iteration {iteration})\n\n"
            f"The code has a failing test/build. Fix it.\n\n"
            f"### Error Output\n```\n{current_error[:3000]}\n```\n\n"
            f"### Original Task\n{original_task[:500]}\n\n"
            f"{_prev_context}"
            f"### Instructions\n"
            f"1. READ the error carefully — it tells you exactly what's wrong\n"
            f"2. Fix ONLY what the error reports — minimum change\n"
            f"3. Do NOT run git commit/push — the framework handles that\n"
            f"4. Do NOT run the test yourself — the framework verifies after your edit\n"
        )

        # Agent makes the fix — uses a LIGHTWEIGHT inline agent that edits cwd directly
        # (NOT run_claude_code which creates its own tmpdir)
        files_changed = await _inline_fix(
            cwd=cwd,
            fix_task=fix_task,
            project_id=project_id,
        )

        if not files_changed:
            history.append({
                "iteration": iteration,
                "action": "agent_failed",
                "error": "No changes made",
                "kept": False,
            })
            print(f"[ratchet] Iteration {iteration}: agent made no changes", flush=True)
            continue

        description = f"Changed: {', '.join(files_changed[:3])}"

        # Run local test — this is the ratchet measurement
        if on_status:
            await on_status(f"🧪 Ratchet #{iteration}: testing locally (`{verify_cmd}`)...")

        test_result = await asyncio.get_event_loop().run_in_executor(
            None, lambda: run_local_test(cwd, verify_cmd)
        )

        print(f"[ratchet] Iteration {iteration}: test {'PASSED' if test_result.passed else 'FAILED'} ({test_result.duration_seconds}s)", flush=True)

        if test_result.passed:
            # SUCCESS — tests pass locally. Commit and push.
            if on_status:
                await on_status(f"✅ Ratchet #{iteration}: local test passed! Pushing fix...")

            history.append({
                "iteration": iteration,
                "action": "fix_applied",
                "files": files_changed,
                "description": description,
                "test_duration": test_result.duration_seconds,
                "kept": True,
            })

            # Commit (deadline values below are deadlock-breakers — any real
            # git command on this repo should finish in seconds, not minutes)
            safe_run(["git", "add", "-A"], cwd=cwd, deadline_seconds=300)
            safe_run(
                ["git", "commit", "-m", f"fix(ratchet): CI fix iteration {iteration}"],
                cwd=cwd, deadline_seconds=300,
            )

            # Push
            if github_token:
                push_url = f"https://x-access-token:{github_token}@github.com/{repo_full}.git"
                safe_run(
                    ["git", "remote", "set-url", "origin", push_url],
                    cwd=cwd, deadline_seconds=60,
                )

            push_r = safe_run(
                ["git", "push", "origin", branch],
                cwd=cwd, deadline_seconds=900,
            )

            if not push_r.ok:
                _err = (push_r.stderr or push_r.error)[:200]
                print(f"[ratchet] Push failed: {_err}", flush=True)
                return RatchetResult(
                    success=False, iterations=iteration,
                    files_changed=files_changed,
                    message=f"Fix passed local test but push failed: {_err}",
                    history=history,
                )

            sha = safe_run(
                ["git", "rev-parse", "HEAD"],
                cwd=cwd, deadline_seconds=60,
            ).stdout.strip()

            return RatchetResult(
                success=True,
                iterations=iteration,
                files_changed=files_changed,
                commit_sha=sha,
                message=f"Fixed in {iteration} iteration(s). Local test passed.",
                history=history,
            )

        else:
            # FAILED — revert and try again with the NEW error
            if on_status:
                _short_err = test_result.error_output[:100].replace('\n', ' ')
                await on_status(f"❌ Ratchet #{iteration}: test failed. Reverting, trying again... ({_short_err})")

            # Revert all changes
            safe_run(["git", "checkout", "--", "."], cwd=cwd, deadline_seconds=300)
            safe_run(["git", "clean", "-fd"], cwd=cwd, deadline_seconds=300)

            history.append({
                "iteration": iteration,
                "action": "fix_reverted",
                "files": files_changed,
                "description": description,
                "error": test_result.error_output[:500],
                "test_duration": test_result.duration_seconds,
                "kept": False,
            })

            # Feed the LOCAL error back to the agent for next iteration
            current_error = test_result.error_output

    # Max iterations exhausted
    return RatchetResult(
        success=False,
        iterations=max_iterations,
        message=f"Could not fix after {max_iterations} attempts.",
        history=history,
    )
