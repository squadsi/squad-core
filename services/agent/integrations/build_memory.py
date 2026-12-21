"""integrations/build_memory.py — per-stack memory profiles for the builder sandbox,
OOM detection, one low-memory retry, and an honest "build could not run: memory"
(Squad fix #8b, 2026-11-16).

Facts (prod, read-only, 2026-11-16 — see out/squad-fix-sq-fix8-env-2026-11-16.md):
  * builder container cap 5120 MiB (+512 MiB swap), shared by every /run (MAX_PARALLEL
    ≥ 2, the /run memory admission gate waits for 1.5 GiB headroom before a child starts);
  * Acme V1 (acme.sln, net8, clean, no node reuse) peaks at 1.69 GiB
    (measured 2026-11-01 in the builder image) — it fits; it crashed only when the
    cap was 3 GiB and shared (csc "exited with code 137", 10-13 + 846 memory.max
    events on 10-31);
  * Angular builds died on Node's DEFAULT heap ("Reached heap limit … JavaScript heap
    out of memory": Example 10-01, 10-29); the Acme app's own production scripts
    ask for an 8 GiB heap — more than the whole builder.

Before: an OOM looked like an ordinary red build — preflight then asked the model to
"fix" code that was fine (3 iterations), and the step ended red with nothing saying why.

Now (, default on; "off" = exactly the old single run, no env):
  1. profile_env(command): Node build commands get NODE_OPTIONS
     --max-old-space-size=<cap − 1.5 GiB headroom> (3584 MiB on the 5 GiB builder) when
     the command does not set its own heap — the same rule build_runner.py already uses
     for CodeBuild. .NET gets nothing extra on the first run (it fits).
  2. is_oom(...): exit 137 / -9 / SIGKILL, MSBuild 'exited with code 137', Node heap
     exhaustion, "Killed".
  3. ONE retry with the stack's low-memory variant: .NET → -m:1
     -p:UseSharedCompilation=false -nodeReuse:false + DOTNET_GCConserveMemory /
     workstation GC; Node → NG_BUILD_MAX_WORKERS=1, NG_BUILD_PARALLEL_TS=0, heap kept at
     the profile (the swap-equivalent: trade speed for peak memory).
  4. Still OOM → the output starts with OOM_MARKER "[builder] build could not run: memory"
     + a plain sentence; preflight classifies it as a setup failure (missing_tool
     "memory", never a code error), the finalize build records verdict "oom" and the
     success gate holds the PR with the blocker "build could not run: memory".

PURE except retry_if_oom (calls the injected runner). Never raises.
"""
from __future__ import annotations

import os
import re
from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.build_memory")

OOM_MARKER = "[builder] build could not run: memory"
OOM_TOOL = "memory"
_OFF = ("off", "0", "false", "no")

# Per-stack resource profiles (MiB). cap = the builder container's memory.max.
PROFILES = {
    "dotnet": {"cap_mb": 5120, "measured_peak_mb": 1731,
               "first_env": {}, "low_env": {"DOTNET_GCConserveMemory": "7", "DOTNET_gcServer": "0",
                                            "UseSharedCompilation": "false"}},
    "node": {"cap_mb": 5120, "headroom_mb": 1536,
             "low_env": {"NG_BUILD_MAX_WORKERS": "1", "NG_BUILD_PARALLEL_TS": "0"}},
}

_OOM_RE = re.compile(
    r"exited with code 137|exit(?:ed)? (?:with )?(?:code|status) 137|"
    r"JavaScript heap out of memory|Reached heap limit|Ineffective mark-compacts near heap limit|"
    r"FATAL ERROR: .{0,80}Allocation failed|OutOfMemoryException|"
    r"(?:^|\n)\s*Killed\s*(?:$|\n)|Cannot allocate memory|std::bad_alloc", re.I)
_DOTNET_VERB = re.compile(r"\bdotnet\s+(build|test|publish|msbuild|pack)\b")
_NODE_CMD = re.compile(r"(?:^|[\s;&|(])(?:npx\s+)?(?:ng|npm|pnpm|yarn|node|vite|webpack|next|nuxt|tsc|nx)\b")


def enabled() -> bool:
    try:
        return True
    except Exception as e:  # noqa: BLE001 — flag store unreadable → env / default on
        _log.debug("build_memory.flag_read_failed", error=type(e).__name__)
        return True


def stack_of(command: str) -> str:
    """PURE. 'dotnet' | 'node' | '' for a shell command."""
    c = command or ""
    if re.search(r"\bdotnet\b", c):
        return "dotnet"
    if _NODE_CMD.search(c):
        return "node"
    return ""


def node_heap_mb(cap_mb: Optional[int] = None) -> int:
    p = PROFILES["node"]
    cap = int(cap_mb or os.getenv("SQ_BUILDER_MEM_CAP_MB") or p["cap_mb"])
    return max(1024, cap - int(p["headroom_mb"]))


def profile_env(command: str) -> dict:
    """PURE (env read). Extra env for the FIRST run of a build command ({} = none)."""
    if stack_of(command) == "node" and "max-old-space-size" not in (command or "") \
            and "max_old_space_size" not in (command or ""):
        return {"NODE_OPTIONS": f"--max-old-space-size={node_heap_mb()}"}
    return {}


def is_oom(returncode: Any, text: str = "", timed_out: bool = False) -> bool:
    """PURE. Did the command die for memory (not a code error, not a timeout)?"""
    if timed_out:
        return False
    try:
        rc = int(returncode)
    except (TypeError, ValueError):
        _log.debug("build_memory.rc_not_int", rc=repr(returncode)[:40])
        rc = 0
    if rc in (137, -9):
        return True
    return rc != 0 and bool(_OOM_RE.search(text or ""))


def low_memory_variant(command: str) -> tuple:
    """PURE. (command, extra env, label) for the one low-memory retry; command '' = none."""
    st = stack_of(command)
    if st == "dotnet":
        cmd = _DOTNET_VERB.sub(lambda m: m.group(0) + " -m:1 -p:UseSharedCompilation=false -nodeReuse:false",
                               command)
        return cmd, dict(PROFILES["dotnet"]["low_env"]), "dotnet -m:1, no compiler server, conserve-memory GC"
    if st == "node":
        env = {**profile_env(command), **PROFILES["node"]["low_env"]}
        return command, env, f"node heap {node_heap_mb()} MiB, 1 build worker"
    return "", {}, ""


def oom_text(command: str, label: str) -> str:
    """The plain sentence every surface shows when even the retry ran out of memory."""
    return (f"{OOM_MARKER} — the build sandbox ran out of memory running "
            f"`{(command or '')[:160]}`, also after one retry with low-memory settings ({label or 'none'}). "
            "This is a capacity limit on Squad's side, not an error in your code: do not change "
            "code because of it. The build was NOT verified.")


def retry_if_oom(command: str, cwd: str, timeout: int, res: Any, runner: Callable) -> Any:
    """res = the first run's BuilderRunResult. OOM → one low-memory retry via
    runner(cmd, cwd, timeout, env=...); still OOM → the result is marked with
    OOM_MARKER. Anything else → res unchanged. Never raises (a failing retry call
    re-raises the builder's own BuilderUnavailable, like the first call would)."""
    if res is None or not enabled():
        return res
    text = f"{getattr(res, 'stdout', '') or ''}\n{getattr(res, 'stderr', '') or ''}"
    if not is_oom(getattr(res, "returncode", 0), text, bool(getattr(res, "timed_out", False))):
        return res
    cmd2, env2, label = low_memory_variant(command)
    _log.warning("build_memory.oom", build_stack=stack_of(command), rc=getattr(res, "returncode", None),
                 retry=bool(cmd2), command=(command or "")[:160])
    res2 = runner(cmd2, cwd, timeout, env=env2) if cmd2 else res
    if cmd2 and not is_oom(getattr(res2, "returncode", 0),
                           f"{getattr(res2, 'stdout', '') or ''}\n{getattr(res2, 'stderr', '') or ''}",
                           bool(getattr(res2, "timed_out", False))):
        _log.info("build_memory.retry_ok", build_stack=stack_of(command), ok=bool(getattr(res2, "ok", False)))
        note = f"[builder] the first run was killed for memory; re-ran with low-memory settings ({label}).\n"
        try:
            res2.stdout = note + (res2.stdout or "")
        except AttributeError:
            _log.debug("build_memory.note_skipped")
        return res2
    _log.error("build_memory.oom_after_retry", build_stack=stack_of(command), command=(command or "")[:160])
    try:
        res2.stderr = (res2.stderr or "") + "\n" + oom_text(command, label)   # at the END: callers keep the tail
        if not getattr(res2, "returncode", 0):
            res2.returncode = 137
    except AttributeError:
        _log.debug("build_memory.mark_skipped")
    return res2


def is_oom_marked(text: str) -> bool:
    """PURE. The output carries the final 'could not run: memory' verdict."""
    return OOM_MARKER in (text or "")


__all__ = ["enabled", "stack_of", "profile_env", "is_oom", "low_memory_variant", "retry_if_oom",
           "is_oom_marked", "oom_text", "node_heap_mb", "PROFILES", "OOM_MARKER", "OOM_TOOL"]
