"""
workspace/safe_subprocess.py — Non-deadlocking subprocess runner.

Why this exists
===============
`subprocess.run(..., capture_output=True)` can deadlock forever on git operations
(and anything that spawns grandchildren) because:

  1. `git` over HTTPS spawns `git-remote-https`, which may spawn further helpers
     (credential cache, ssh-askpass, etc).
  2. The grandchildren inherit stdout/stderr file descriptors from their parent.
  3. When the top-level `git` exits, the grandchildren keep the write-end of the
     stdout pipe open.
  4. Python's `_communicate()` sits in `os.read(pipe_fd, ...)` waiting for EOF
     that never comes, because someone still holds the write end.

The Python process then blocks forever in the `pipe_read` kernel state. No
timeout argument on `subprocess.run()` rescues you from this — the old
Squad ratchet used `timeout=60` / `timeout=300`, which *did* unblock the
thread (via TimeoutExpired → SIGKILL on the direct child), but that still left
grandchildren orphaned and the ratchet session in a broken half-state.

This module fixes the problem at the root:

  1. Spawn the child in its own session (`start_new_session=True`), so we have
     a process *group* we can kill as one unit.
  2. Drain stdout / stderr on dedicated reader threads into in-memory buffers.
     A blocked reader thread CANNOT block the main thread.
  3. Wait for the child in a poll loop. If a watchdog deadline is set and
     exceeded, `os.killpg(pgid, SIGKILL)` takes out the entire tree — child,
     grandchildren, any git helper, the lot.
  4. Return a structured result with `ok`, `returncode`, `stdout`, `stderr`,
     and `watchdog_fired`. Failures are data, not exceptions. The caller
     decides whether the failure is fatal to the session or just feedback for
     the next iteration.

Callers in the Squad pipeline (ratchet, local_repo, local_tools, pipeline
stages) use this in place of `subprocess.run()`. There are **no** per-stage
asyncio timeouts on top of this — the watchdog is the only deadline, and it's
generous enough (measured in tens of minutes) that real work never hits it.
Only actual deadlocks fire it.
"""

from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Optional

from workspace.child_env import build_child_env

# Env vars that prevent git from spawning interactive / helper subprocesses
# which are the #1 cause of inherited-pipe deadlocks.
_GIT_SAFE_ENV = {
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_ASKPASS": "/bin/true",
    "SSH_ASKPASS": "/bin/true",
    "GCM_INTERACTIVE": "Never",
    "GIT_HTTP_LOW_SPEED_LIMIT": "1000",  # bytes/s — abort a dead network
    "GIT_HTTP_LOW_SPEED_TIME": "60",     # after 60s of <1KB/s
}


@dataclass
class SafeRunResult:
    """
    Structured result of a safe_run call. Failures are returned, not raised.

    Callers should check `.ok` first. If False, `.stderr` and `.error`
    explain what went wrong; the caller decides whether this is fatal or
    just feedback for a retry loop.
    """
    ok: bool
    returncode: int
    stdout: str
    stderr: str
    duration_seconds: float
    watchdog_fired: bool = False
    error: str = ""
    command: list[str] = field(default_factory=list)

    @property
    def combined_output(self) -> str:
        return (self.stdout or "") + (("\n" + self.stderr) if self.stderr else "")


def _drain_pipe(pipe, sink: bytearray, lock: threading.Lock) -> None:
    """Reader thread: pull from a pipe until EOF, append to shared sink.

    Uses read1() instead of read() so we return data as soon as it's
    available, rather than waiting for BufferedReader's internal 8KB buffer
    to fill. Full buffering is what causes the grandchild-pipe deadlock to
    also steal the real output.
    """
    # Prefer read1() on BufferedReader; fall back to read() for raw pipes.
    reader = getattr(pipe, "read1", None) or pipe.read
    try:
        while True:
            chunk = reader(8192)
            if not chunk:
                return
            with lock:
                sink.extend(chunk)
    except Exception:
        return
    finally:
        try:
            pipe.close()
        except Exception:
            pass


def _kill_process_group(pgid: Optional[int], direct_pid: Optional[int] = None) -> None:
    """Send SIGKILL to an entire process group. Safe on missing pids/pgid."""
    if pgid is not None:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError:
            pass
    if direct_pid is not None:
        try:
            os.kill(direct_pid, signal.SIGKILL)
        except Exception:
            pass


# ── Destructive-git guard (mattpocock/skills guardrail adoption, 2026-10-16) ──
# A force-push or `git stash drop/clear` can PERMANENTLY destroy pushed/stashed work.
# SquadCode already states "NEVER force-push" in several places (pr_lifecycle/branch.py,
# agent/ci/push_replayer.py, v2/tools/local_tools.py) — this CENTRALIZES it at the one
# chokepoint every git subprocess flows through, so no present or future code path can
# silently introduce a work-destroying op. Deliberately NOT blocked: `reset --hard` and
# `clean -fdx` — they are load-bearing for workspace-pool reuse, failure-isolation
# rollback, and syncing a customer clone to its own remote (local_repo). A caller with a
# genuinely legitimate force-push passes allow_force_push=True (audited, explicit).
# (on | off; default on) → off for instant rollback.
def _git_destructive_reason(cmd) -> str:
    """'' if safe; else a short reason a force-push / stash-drop/clear was detected in
    this git argv. Pure; robust to `git -C <path>` and flag ordering. Only inspects an
    argv LIST (every git call in the codebase uses one) — a shell string is left alone."""
    if not (isinstance(cmd, (list, tuple)) and len(cmd) >= 2):
        return ""
    base = str(cmd[0]).rsplit("/", 1)[-1]
    if base != "git" and not base.startswith("git-"):  # the git family, not github-*
        return ""
    args = [str(a) for a in cmd[1:]]
    if "push" in args:
        if any(
            a in ("--force", "-f", "--force-with-lease", "--mirror", "--delete", "-d")
            or a.startswith("--force-with-lease=")
            for a in args
        ):
            return ("force/destructive push (--force/-f/--force-with-lease/--mirror/"
                    "--delete) — can overwrite or delete pushed work")
        # a leading-'+' refspec (git push origin +branch) is a force push by another name
        if any(a.startswith("+") and len(a) > 1 for a in args):
            return "force push via +refspec (git push origin +branch) — can overwrite pushed work"
    if "stash" in args and ("drop" in args or "clear" in args):
        return "git stash drop/clear — permanently discards stashed work"
    return ""


def safe_run(
    cmd: list[str] | str,
    *,
    cwd: Optional[str] = None,
    env: Optional[dict] = None,
    shell: bool = False,
    input_data: Optional[bytes] = None,
    deadline_seconds: Optional[float] = None,
    errors: str = "replace",
    extra_git_env: bool = True,
    allow_force_push: bool = False,
) -> SafeRunResult:
    """
    Run a subprocess without risking pipe-deadlock. Never raises on process
    failure — returns a SafeRunResult with `ok=False` instead.

    Output is always returned as decoded str (utf-8, errors=replace).

    Args:
        cmd: argv list, or string when shell=True. Bug #120: prefer the
             argv list whenever possible — string + shell=True is a shell
             injection footgun if any argument comes from user input.
             Use `shlex.quote()` per fragment when you must use shell=True.
        cwd: working directory.
        env: explicit per-call additions layered over the ALLOWLISTED base
            env (workspace/child_env.build_child_env). The parent's
            os.environ is never inherited wholesale.
        shell: use the shell (only for cmd=str cases that truly need it).
        input_data: bytes to send on stdin, or None to use /dev/null.
        deadline_seconds: watchdog cap. None means no watchdog (waits forever,
            but still won't deadlock on pipes because reader threads drain
            them independently). Recommended values: git ops ~900s, builds
            ~1800s, test runs ~2700s. These are deadlock-breakers, NOT user
            time budgets. Real work must always finish before they fire.
        errors: decode error handler (default "replace" — never raise on
            invalid UTF-8).
        extra_git_env: inject GIT_TERMINAL_PROMPT=0 etc. so git can't hang
            waiting on a credential prompt. Harmless for non-git commands.
        allow_force_push: escape hatch for a genuinely legitimate force-push. Default
            False → the destructive-git guard returns a failed result (never spawns) for
            a force/destructive push or `stash drop/clear`. Pass True only for an
            audited, safe case.

    Returns:
        SafeRunResult. Check `.ok` first. `.watchdog_fired` tells you whether
        the deadline killed the process group.
    """
    start = time.time()
    # Destructive-git guard — fail as DATA (the module contract), never spawn.
    if not allow_force_push:
        _blocked = _git_destructive_reason(cmd)
        if _blocked:
            return SafeRunResult(
                ok=False, returncode=-1, stdout="",
                stderr=f"BLOCKED by Squad destructive-git guard: {_blocked}",
                duration_seconds=0.0,
                error=f"destructive_git_blocked: {_blocked}",
                command=list(cmd) if isinstance(cmd, (list, tuple)) else [cmd],
            )
    # W1 security: the child env is built from an ALLOWLIST (workspace/child_env)
    # — never a copy of os.environ, which holds every production secret. `env`
    # is the explicit per-call overlay (e.g. git_auth_env(token) for one push).
    full_env = build_child_env(env)
    if extra_git_env:
        for k, v in _GIT_SAFE_ENV.items():
            full_env.setdefault(k, v)

    stdin_arg = subprocess.PIPE if input_data is not None else subprocess.DEVNULL

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            env=full_env,
            shell=shell,
            stdin=stdin_arg,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,   # ← new process group: killpg takes everyone
            close_fds=True,
        )
    except FileNotFoundError as e:
        return SafeRunResult(
            ok=False, returncode=-1, stdout="", stderr=str(e),
            duration_seconds=time.time() - start,
            error=f"executable not found: {e}",
            command=list(cmd) if isinstance(cmd, list) else [cmd],
        )
    except Exception as e:
        return SafeRunResult(
            ok=False, returncode=-1, stdout="", stderr=str(e),
            duration_seconds=time.time() - start,
            error=f"spawn failed: {e}",
            command=list(cmd) if isinstance(cmd, list) else [cmd],
        )

    # Capture the process group id NOW, while the direct child is definitely
    # alive. Once Popen reaps the child, proc.pid is no longer a valid input
    # to os.getpgid (ProcessLookupError). But the pgid itself lives as long
    # as any member of the group is alive — including grandchildren holding
    # our pipes open. Keeping a handle lets us kill them all later.
    try:
        pgid = os.getpgid(proc.pid)
    except ProcessLookupError:
        pgid = None

    stdout_buf = bytearray()
    stderr_buf = bytearray()
    lock = threading.Lock()

    stdout_thread = threading.Thread(
        target=_drain_pipe, args=(proc.stdout, stdout_buf, lock), daemon=True
    )
    stderr_thread = threading.Thread(
        target=_drain_pipe, args=(proc.stderr, stderr_buf, lock), daemon=True
    )
    stdout_thread.start()
    stderr_thread.start()

    if input_data is not None and proc.stdin is not None:
        try:
            proc.stdin.write(input_data)
            proc.stdin.close()
        except Exception:
            pass

    watchdog_fired = False
    poll_interval = 0.2
    while True:
        rc = proc.poll()
        if rc is not None:
            break
        if deadline_seconds is not None and (time.time() - start) >= deadline_seconds:
            _kill_process_group(pgid, proc.pid)
            watchdog_fired = True
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
            break
        time.sleep(poll_interval)

    # Short grace period for readers to flush after the main process exited
    # cleanly. If they haven't returned in 0.5s, any remaining blockage is
    # from grandchildren holding the write-ends — kill the whole group to
    # force EOF on the reader side. This is the deadlock-breaker.
    stdout_thread.join(timeout=0.5)
    stderr_thread.join(timeout=0.5)
    if stdout_thread.is_alive() or stderr_thread.is_alive():
        _kill_process_group(pgid, None)
        stdout_thread.join(timeout=2)
        stderr_thread.join(timeout=2)
        # If they STILL won't die we accept losing them — they're daemon
        # threads and will be reaped at process exit. Main flow continues.

    returncode = proc.returncode if proc.returncode is not None else -1

    stdout_s = bytes(stdout_buf).decode("utf-8", errors=errors)
    stderr_s = bytes(stderr_buf).decode("utf-8", errors=errors)

    ok = (returncode == 0) and not watchdog_fired
    error = ""
    if watchdog_fired:
        error = f"watchdog killed process group after {deadline_seconds:.0f}s (deadlock breaker)"
    elif returncode != 0:
        error = f"exit code {returncode}"

    return SafeRunResult(
        ok=ok,
        returncode=returncode,
        stdout=stdout_s,
        stderr=stderr_s,
        duration_seconds=time.time() - start,
        watchdog_fired=watchdog_fired,
        error=error,
        command=list(cmd) if isinstance(cmd, list) else [cmd],
    )
