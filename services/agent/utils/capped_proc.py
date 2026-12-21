"""utils/capped_proc.py — run a CPU / memory heavy PURE function in a capped child process.

Audit 2026-11-23 (owner):
  * 04:02:20 the worker was OOM-killed at 4.6 GB (its container cap) during the weekly atlas k-means
    (workspace ws_771defe34d96, 5114 nodes, 74 s) — in a THREAD of the worker, so its memory counted against
    the worker and the kernel killed the whole worker (every running customer job with it);
  * 2026-11-22 12:30 the worker's event loop starved for 10 min: two lifecycle_graph regex passes and a
    TypeScript route_truth extraction ran as threads; regex / numpy C calls hold the GIL, so neither the
    heartbeat nor the deadman thread ran.

run_capped(target, payload) runs "module:function"(payload) in a fresh python process:
  * RLIMIT_AS (memory) and RLIMIT_CPU caps, nice 10, one BLAS / OpenMP thread — a runaway dies ALONE
    (MemoryError / SIGKILL / SIGXCPU) and the worker keeps running;
  * a wall-clock timeout (the child is killed);
  * the parent only WAITS (no GIL held) — the worker's loop and heartbeat keep running;
  * payload / result travel as pickle files in a private temp dir.

Raises CappedError on any child failure; callers decide (skip, "unknown" verdict). ChildImportError (a subclass)
when the child could not even import the target — callers may fall back to in-process then, because that is a
deployment problem, not a heavy input. Flag off (heavy-subprocess off) → callers run in-process as before.
"""
from __future__ import annotations

import os
import pickle
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.capped_proc")

_OFF = ("0", "off", "false", "no")
CHILD_ENV = "SQCAP_CHILD"          # internal env of the child (not a flag)
DEFAULT_MEM_MB = 1536
RC_IMPORT = 3
RC_ERROR = 4
_AGENT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class CappedError(RuntimeError):
    """The capped child failed (memory, CPU, timeout, exception)."""


class ChildImportError(CappedError):
    """The child could not import the target (deployment problem — not a heavy input)."""


def in_child() -> bool:
    return os.getenv(CHILD_ENV, "") == "1"


def enabled() -> bool:
    if in_child():
        return False                     # never nest: a child runs its target in-process
    return True


def _int_env(name: str, default: int, floor: int) -> int:
    try:
        return max(floor, int(os.getenv(name, str(default)) or default))
    except ValueError:
        _log.debug("capped_proc.bad_int_env", name=name)
        return default


def _apply_caps() -> None:
    """In the CHILD, first thing (no preexec_fn: unsafe in the multi-threaded worker): nice 10, RLIMIT_AS, RLIMIT_CPU."""
    import resource  # noqa: PLC0415
    try:
        os.nice(10)
    except OSError as e:
        _log.debug("capped_proc.nice_failed", error=type(e).__name__)
    mem = _int_env("SQCAP_MEM_MB", 0, 0)
    cpu = _int_env("SQCAP_CPU_S", 0, 0)
    try:
        if mem:
            resource.setrlimit(resource.RLIMIT_AS, (mem * 1024 * 1024, mem * 1024 * 1024))
        if cpu:
            resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu + 5))
    except (ValueError, OSError) as e:
        _log.warning("capped_proc.rlimit_failed", error=type(e).__name__)


def run_capped(target: str, payload: Any, *, mem_mb: Optional[int] = None, cpu_s: int = 300,
               timeout_s: int = 600, label: str = "") -> Any:
    """target(payload) in a capped child → its return value. BLOCKING (call it from a thread, e.g.
    asyncio.to_thread). Raises CappedError / ChildImportError."""
    mem = int(mem_mb or DEFAULT_MEM_MB)
    d = tempfile.mkdtemp(prefix="sqcap-")
    t0 = time.monotonic()
    try:
        inp, out = os.path.join(d, "in.pkl"), os.path.join(d, "out.pkl")
        with open(inp, "wb") as f:
            pickle.dump(payload, f, protocol=pickle.HIGHEST_PROTOCOL)
        pp = os.environ.get("PYTHONPATH")
        env = {**os.environ, CHILD_ENV: "1", "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1",
               "MKL_NUM_THREADS": "1", "NUMEXPR_NUM_THREADS": "1", "SQCAP_MEM_MB": str(mem),
               "SQCAP_CPU_S": str(int(cpu_s)), "PYTHONPATH": _AGENT_ROOT + (os.pathsep + pp if pp else "")}
        try:
            p = subprocess.run([sys.executable, "-m", "utils.capped_proc", target, inp, out], cwd=_AGENT_ROOT,
                               env=env, capture_output=True, text=True,
                               timeout=timeout_s)
        except subprocess.TimeoutExpired as e:
            raise CappedError(f"{label or target}: timeout after {timeout_s}s") from e
        took = round(time.monotonic() - t0, 1)
        if p.returncode == RC_IMPORT:
            raise ChildImportError(f"{label or target}: child import failed: {(p.stderr or '')[-300:]}")
        if p.returncode != 0 or not os.path.exists(out):
            err = p.stderr or ""
            why = ("memory" if ("MemoryError" in err or p.returncode in (-9, 137)) else
                   "cpu" if p.returncode in (-24, 152) else f"rc={p.returncode}")
            raise CappedError(f"{label or target}: child failed ({why}, {took}s): {err[-300:]}")
        with open(out, "rb") as f:
            res = pickle.load(f)
        _log_done(label or target, took, mem)
        return res
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _log_done(label: str, took: float, mem: int) -> None:
    _log.info("capped_proc.done", target=label[:80], s=took, mem_mb=mem)


def _child(argv: list) -> int:
    target, inp, out = argv[0], argv[1], argv[2]
    _apply_caps()
    try:
        import importlib  # noqa: PLC0415
        mod, fn = target.split(":", 1)
        func = getattr(importlib.import_module(mod), fn)
    except Exception as e:  # noqa: BLE001
        _log.warning("capped_proc.child_import_failed", target=target, error=f"{type(e).__name__}: {str(e)[:200]}")
        return RC_IMPORT
    try:
        with open(inp, "rb") as f:
            payload = pickle.load(f)
        res = func(payload)
        tmp = out + ".tmp"
        with open(tmp, "wb") as f:
            pickle.dump(res, f, protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(tmp, out)
        return 0
    except MemoryError:
        sys.stderr.write("MemoryError\n")      # the parent reads "memory" from this line
        _log.warning("capped_proc.child_memory", target=target)
        return RC_ERROR
    except Exception as e:  # noqa: BLE001
        sys.stderr.write(f"{type(e).__name__}: {str(e)[:500]}\n")
        _log.warning("capped_proc.child_raised", target=target, error=type(e).__name__)
        return RC_ERROR


if __name__ == "__main__":
    sys.exit(_child(sys.argv[1:]))
