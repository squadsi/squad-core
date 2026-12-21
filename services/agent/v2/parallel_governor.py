"""v2/parallel_governor.py — memory-aware parallel-execution governor.

Why this exists
---------------
A single spec's parallel fan-out could exhaust the box's RAM and wedge
the whole server. On 2026-09-30 a `spec_executing_parallel` spec OOM-
wedged an 8GB EC2 box and took down all of squad.example.com for ~1h.
The heavy fan-outs (DAG-parallel project chains, per-milestone execution,
per-project builds, per-project finalize, and the resumer's unbounded
retry gather) each spawn branches that clone a repo, run a build, or
drive a browser — hundreds of MB to GBs of RSS each. Enough of them at
once and the kernel OOM-killer (or a thrash-to-death swap) takes the
process out mid-run.

What this does
--------------
`MemoryGovernor` is an async admission gate that AUGMENTS the existing
concurrency semaphores. Effective permits are still bounded by the
configured cap, BUT the governor refuses to admit a NEW heavy branch
while system available memory is below a floor — it waits/serializes
until memory recovers (or a bounded timeout elapses, after which it
fails OPEN and admits, logging a warning). This turns a hard OOM-wedge
into a graceful slowdown.

Hard design rules
-----------------
* FAIL-OPEN. If memory can't be read, or anything in the governor
  raises, behave EXACTLY like today's plain semaphore — never deadlock,
  never hard-block a spec forever. Every admission wait is bounded by a
  timeout that falls back to admitting.
* NEVER MORE PARALLEL. The governor only ever makes concurrency MORE
  conservative than the caller's cap, never less.
* PURE-ISH + UNIT-TESTABLE. `available_memory_mb()` and `should_admit()`
  are pure functions with injectable readers so the memory-signal
  branches and the admission decision are tested with injected values,
  no real /proc or cgroup needed.
* NO HARD DEPS. psutil is optional-only; the module imports fine and
  works without it.
"""
from __future__ import annotations

import asyncio
import os
import time
from typing import Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.parallel_governor")


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        _log.warning("parallel_governor.bad_int_flag", flag=name, raw=raw[:32],
                     fallback=default)
        return default


def max_heavy_branches() -> int:
    """Hard cap on concurrent HEAVY branches — an upper bound the
    governor applies IN ADDITION to (never above) the caller's own cap.
    Default 4, deliberately lower than unified.py's effective 10."""
    return max(1, _env_int("SQ_PARALLEL_MAX_BRANCHES", 4))


# Under the SOFT floor we serialize down to this small N (a mild
# slowdown, not a full stop) so a slightly-tight box still makes decent
# progress. Under the HARD floor we drop to 1 (in_flight == 0). This is
# what makes SQ_PARALLEL_MEM_HARD_MB a REAL, distinct knob rather than a
# duplicate of the soft floor.
_SOFT_FLOOR_MAX_INFLIGHT = 2


def mem_floor_mb() -> int:
    """Soft floor. When available memory is below this (but at/above the
    hard floor), throttle to at most `_SOFT_FLOOR_MAX_INFLIGHT` (2) heavy
    branches at a time — a mild slowdown while memory is merely tight.
    Hold further branches until an in-flight one finishes or memory
    recovers. Default 1500 MB."""
    return max(0, _env_int("SQ_PARALLEL_MEM_FLOOR_MB", 1500))


def mem_hard_mb() -> int:
    """Hard floor — STRICTER than the soft floor. Below this, admit at
    most ONE heavy branch (in_flight == 0); every other NEW branch holds
    until memory recovers (existing in-flight branches keep running). The
    single always-admitted branch guarantees a spec never hard-blocks on
    an already-tight box. Default 800 MB (must be < the soft floor to be
    meaningful)."""
    return max(0, _env_int("SQ_PARALLEL_MEM_HARD_MB", 800))


def admit_timeout_s() -> float:
    """Max seconds to wait for memory to recover before failing OPEN
    (admitting anyway, with a logged warning). Bounds the graceful-
    slowdown so a genuinely stuck box never hard-blocks a spec forever.
    Default 120s."""
    val = _env_int("SQ_PARALLEL_ADMIT_TIMEOUT_S", 120)
    return float(max(1, val))


def poll_interval_s() -> float:
    """How often to re-check memory while holding a branch back. Default
    2s — cheap reads, responsive recovery."""
    val = _env_int("SQ_PARALLEL_POLL_MS", 2000)
    return max(0.05, val / 1000.0)


# ─────────────────────────────────────────────────────────────────────
# Memory signal — robust, layered, fail-open.
#
# Order of preference:
#   1. cgroup v2   — /sys/fs/cgroup/memory.max - memory.current
#   2. cgroup v1   — memory.limit_in_bytes - memory.usage_in_bytes
#   3. /proc/meminfo MemAvailable
#   4. psutil.virtual_memory().available   (only if psutil installed)
#
# Each reader is injectable so unit tests exercise every branch with
# fabricated values. A reader returns available-MB as a float, or None
# if it can't read / doesn't apply (e.g. cgroup with no memory limit set
# reports a sentinel "max" → treat as "not constrained here", fall
# through). If EVERY reader returns None, `available_memory_mb()`
# returns None and the governor fails OPEN.
# ─────────────────────────────────────────────────────────────────────

# cgroup v2 reports "max" (no limit) as the literal string "max"; some
# kernels use a huge sentinel. Anything at/above this is "unconstrained".
_CGROUP_UNLIMITED = 1 << 62


def _read_file(path: str) -> Optional[str]:
    try:
        with open(path, "r") as fh:
            return fh.read()
    except (OSError, ValueError) as e:
        # Expected on non-Linux / missing cgroup files — the caller falls
        # through to the next reader. Debug-only (not a real failure).
        _log.debug("parallel_governor.read_file_missing", path=path, error=str(e)[:80])
        return None


def read_cgroup_v2(read_file: Callable[[str], Optional[str]] = _read_file
                   ) -> Optional[float]:
    """cgroup v2 available MB = (memory.max - memory.current). Returns
    None when unavailable or when memory.max is 'max'/unlimited (not a
    real ceiling → let a lower layer answer)."""
    raw_max = read_file("/sys/fs/cgroup/memory.max")
    raw_cur = read_file("/sys/fs/cgroup/memory.current")
    if raw_max is None or raw_cur is None:
        return None
    raw_max = raw_max.strip()
    if raw_max == "max":
        return None
    try:
        limit = int(raw_max)
        current = int(raw_cur.strip())
    except ValueError as e:
        _log.debug("parallel_governor.cgroup_v2_parse_failed", error=str(e)[:80])
        return None
    if limit <= 0 or limit >= _CGROUP_UNLIMITED:
        return None
    avail = (limit - current) / (1024.0 * 1024.0)
    return max(0.0, avail)


def read_cgroup_v1(read_file: Callable[[str], Optional[str]] = _read_file
                   ) -> Optional[float]:
    """cgroup v1 available MB = (limit_in_bytes - usage_in_bytes).
    Returns None when unavailable or the limit is the unlimited
    sentinel."""
    raw_lim = read_file("/sys/fs/cgroup/memory/memory.limit_in_bytes")
    raw_use = read_file("/sys/fs/cgroup/memory/memory.usage_in_bytes")
    if raw_lim is None or raw_use is None:
        return None
    try:
        limit = int(raw_lim.strip())
        usage = int(raw_use.strip())
    except ValueError as e:
        _log.debug("parallel_governor.cgroup_v1_parse_failed", error=str(e)[:80])
        return None
    if limit <= 0 or limit >= _CGROUP_UNLIMITED:
        return None
    avail = (limit - usage) / (1024.0 * 1024.0)
    return max(0.0, avail)


def read_proc_meminfo(read_file: Callable[[str], Optional[str]] = _read_file
                      ) -> Optional[float]:
    """/proc/meminfo MemAvailable (kB) → MB. The kernel's own best
    estimate of memory available for new work without swapping."""
    raw = read_file("/proc/meminfo")
    if not raw:
        return None
    for line in raw.splitlines():
        if line.startswith("MemAvailable:"):
            parts = line.split()
            if len(parts) >= 2:
                try:
                    return int(parts[1]) / 1024.0  # kB → MB
                except ValueError as e:
                    _log.debug("parallel_governor.meminfo_parse_failed",
                               error=str(e)[:80])
                    return None
    return None


def read_psutil() -> Optional[float]:
    """psutil.virtual_memory().available → MB. Optional dep — returns
    None (never raises ImportError out) when psutil isn't installed."""
    try:
        import psutil  # type: ignore  # noqa: PLC0415
    except Exception as e:
        # Optional dep absent → this reader simply doesn't apply.
        _log.debug("parallel_governor.psutil_unavailable", error=str(e)[:80])
        return None
    try:
        return float(psutil.virtual_memory().available) / (1024.0 * 1024.0)
    except Exception as e:  # noqa: BLE001
        _log.debug("parallel_governor.psutil_read_failed", error=str(e)[:120])
        return None


def available_memory_mb(
    *,
    cgroup_v2: Callable[[], Optional[float]] = read_cgroup_v2,
    cgroup_v1: Callable[[], Optional[float]] = read_cgroup_v1,
    meminfo: Callable[[], Optional[float]] = read_proc_meminfo,
    psutil_reader: Callable[[], Optional[float]] = read_psutil,
) -> Optional[float]:
    """Best available-memory estimate in MB, or None if NOTHING can read
    it (→ governor fails open). Tries cgroup v2, then cgroup v1, then
    /proc/meminfo, then psutil. Readers are injected for unit tests.

    Pure w.r.t. its injected readers; never raises (a broken reader is
    caught and treated as None so the next layer answers)."""
    for reader in (cgroup_v2, cgroup_v1, meminfo, psutil_reader):
        try:
            val = reader()
        except Exception as e:  # noqa: BLE001
            _log.debug("parallel_governor.reader_raised",
                       reader=getattr(reader, "__name__", "?"), error=str(e)[:120])
            val = None
        if val is not None:
            return float(val)
    return None


# ─────────────────────────────────────────────────────────────────────
# Admission decision — pure.
# ─────────────────────────────────────────────────────────────────────

def should_admit(
    available_mb: Optional[float],
    in_flight: int,
    cap: int,
    *,
    floor_mb: Optional[int] = None,
    hard_mb: Optional[int] = None,
) -> bool:
    """Pure admission decision for ONE new heavy branch.

    Rules (memory only ever tightens, never loosens, the cap). The two
    floors are DISTINCT — the hard floor is strictly stricter than the
    soft floor, so SQ_PARALLEL_MEM_HARD_MB is a real, separate knob:
      * available_mb is None   → FAIL OPEN: admit iff under the plain cap.
      * available_mb < hard_mb → admit at most ONE: in_flight == 0. Every
        other new branch holds. The one always-admitted branch means a
        spec never hard-blocks on an already-tight box (the timeout path
        also guards this).
      * available_mb < floor_mb → throttle: admit up to
        `_SOFT_FLOOR_MAX_INFLIGHT` (2) at a time — a mild slowdown while
        memory is merely tight, still stricter than the full cap.
      * otherwise (healthy)     → admit iff in_flight < cap.

    Because the throttle limit is also clamped to `cap`, a caller with
    cap==1 is still never exceeded. `cap` is the caller's own concurrency
    cap; the governor never admits beyond it. `in_flight` is the count of
    heavy branches currently admitted (not yet released)."""
    if cap < 1:
        cap = 1
    if floor_mb is None:
        floor_mb = mem_floor_mb()
    if hard_mb is None:
        hard_mb = mem_hard_mb()

    # Fail-open: no signal → behave like the plain semaphore.
    if available_mb is None:
        return in_flight < cap

    # Below hard floor: admit at most ONE (never hard-block the very first
    # branch, in_flight == 0, so a spec always makes some progress).
    if available_mb < hard_mb:
        return in_flight == 0

    # Below soft floor: throttle to a small N (default 2), but never above
    # the caller's cap.
    if available_mb < floor_mb:
        return in_flight < min(_SOFT_FLOOR_MAX_INFLIGHT, cap)

    # Healthy: plain cap governs.
    return in_flight < cap


# ─────────────────────────────────────────────────────────────────────
# The governor — an async admission gate wrapping a bounded semaphore.
# ─────────────────────────────────────────────────────────────────────

class MemoryGovernor:
    """Memory-aware admission gate for HEAVY parallel branches.

    Usage — wrap each heavy branch::

        gov = MemoryGovernor(cap=4)
        async def branch():
            async with gov.admit():
                await do_heavy_work()   # clone / build / browser
        await asyncio.gather(*[branch() for _ in items])

    The `admit()` context:
      * acquires the underlying bounded semaphore (hard cap = min(cap,
        SQ_PARALLEL_MAX_BRANCHES) when ENABLED), THEN
      * waits (polling memory) until `should_admit` says yes, or until
        `admit_timeout_s()` elapses → fails OPEN and proceeds with a
        logged warning.

    When the master flag is OFF (parallel-governor false`) the
    effective cap is the caller's cap VERBATIM (no MAX_BRANCHES clamp)
    and the memory wait is skipped entirely, so `admit()` degrades to a
    plain `asyncio.Semaphore(caller_cap)` — byte-for-byte today's
    behavior. With `cap=len(items)` at every call site the semaphore is
    non-binding and the revert lever is a true no-op.

    All memory reads are wrapped so a reader exception can never break
    admission; on any internal error the gate fails open.
    """

    def __init__(
        self,
        cap: int,
        *,
        name: str = "heavy",
        mem_reader: Optional[Callable[[], Optional[float]]] = None,
        enabled: Optional[bool] = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], "asyncio.Future"] = asyncio.sleep,
    ):
        # Resolve the master switch FIRST — it decides whether the
        # governor's own SQ_PARALLEL_MAX_BRANCHES ceiling applies at all.
        self._enabled = True if enabled is None else enabled
        # Effective hard cap. When ENABLED, further clamp the caller's cap
        # by the governor's own SQ_PARALLEL_MAX_BRANCHES ceiling (never
        # higher than the caller asked for). When DISABLED, use the
        # caller's cap VERBATIM — with cap=len(items) at every call site
        # this makes the semaphore non-binding, so parallel-governor=
        # false` is a true byte-for-byte no-op (the revert lever really
        # reverts, instead of silently clamping every fan-out to 4).
        caller_cap = max(1, int(cap))
        self._effective_cap = (
            caller_cap if not self._enabled
            else min(caller_cap, max_heavy_branches())
        )
        self._sem = asyncio.Semaphore(self._effective_cap)
        self._name = name
        # Late-bound default: resolve `available_memory_mb` at call time
        # (via module global) so ops/tests can swap the reader after
        # import, and so an explicit reader still wins when passed.
        self._mem_reader = mem_reader
        self._clock = clock
        self._sleep = sleep
        # `_running` = branches that PASSED the memory gate and are
        # executing the wrapped body. This — NOT the count of branches
        # holding a semaphore permit — is what `should_admit`'s
        # `in_flight` means (peers already doing heavy work). A branch
        # waiting at the gate does NOT count as running, which is what
        # lets the floor/hard rules actually serialize.
        self._running = 0
        # Serialize the check-and-admit so two branches can't both read
        # `_running == 0` and both pass the floor gate in the same tick.
        self._gate_lock = asyncio.Lock()

    @property
    def effective_cap(self) -> int:
        return self._effective_cap

    @property
    def in_flight(self) -> int:
        """Branches that passed the gate and are running the body."""
        return self._running

    def admit(self) -> "_AdmitContext":
        """Async context manager: acquire a permit, gate on memory, run,
        release."""
        return _AdmitContext(self)

    async def _acquire_admission(self) -> None:
        """Block until memory allows THIS branch to run, then count it as
        running. Bounded by the admit timeout (fail open). Never raises.

        The semaphore (effective cap) is already held by the caller — so
        at most `effective_cap` branches ever reach here. Among those,
        this method enforces the memory floors: below the soft floor at
        most `_SOFT_FLOOR_MAX_INFLIGHT` run at a time; below the (stricter)
        hard floor at most one runs and new ones hold until an in-flight
        branch finishes or memory recovers.
        """
        if not self._enabled:
            # Flag OFF → plain semaphore behavior; still track running so
            # `in_flight` stays meaningful, but never wait on memory.
            self._running += 1
            return
        deadline = self._clock() + admit_timeout_s()
        floor = mem_floor_mb()
        hard = mem_hard_mb()
        waited = False
        while True:
            # Atomic check-and-admit: hold the gate lock only for the
            # read + decision + increment, never across the sleep.
            async with self._gate_lock:
                reader = self._mem_reader or available_memory_mb
                try:
                    avail = reader()
                except Exception as e:  # noqa: BLE001
                    # Reader blew up → fail open (admit now).
                    _log.warning("parallel_governor.mem_read_failed",
                                 gate=self._name, error=str(e)[:160])
                    self._running += 1
                    return
                if should_admit(avail, self._running, self._effective_cap,
                                floor_mb=floor, hard_mb=hard):
                    self._running += 1
                    if waited:
                        _log.info(
                            "parallel_governor.admitted_after_wait",
                            gate=self._name,
                            available_mb=None if avail is None else round(avail, 1),
                            running=self._running)
                    return
                timed_out = self._clock() >= deadline
                if timed_out:
                    # Fail OPEN — never hard-block a spec forever.
                    self._running += 1
                    _log.warning(
                        "parallel_governor.admit_timeout_fail_open",
                        gate=self._name,
                        available_mb=None if avail is None else round(avail, 1),
                        floor_mb=floor, hard_mb=hard, running=self._running,
                        timeout_s=admit_timeout_s(),
                    )
                    return
                if not waited:
                    _log.info(
                        "parallel_governor.holding_for_memory",
                        gate=self._name,
                        available_mb=None if avail is None else round(avail, 1),
                        floor_mb=floor, hard_mb=hard, running=self._running,
                    )
                    waited = True
            # Released the gate lock before sleeping so a finishing
            # branch can decrement `_running` and let us through.
            try:
                await self._sleep(poll_interval_s())
            except Exception as e:  # noqa: BLE001
                # A non-cancellation error in the poll sleep → fail OPEN
                # rather than spin. NOTE: this deliberately catches only
                # `Exception`; on py3.12 `asyncio.CancelledError` is a
                # BaseException, so a genuine cancel propagates OUT of
                # here (not swallowed) and __aenter__ releases the permit
                # and re-raises — we never run heavy work after a cancel.
                _log.warning("parallel_governor.sleep_failed",
                             gate=self._name, error=str(e)[:120])
                self._running += 1
                return

    async def _acquire_sem(self) -> None:
        """Acquire the concurrency semaphore.

        The semaphore wait is UNBOUNDED by design — it IS the concurrency
        cap, and blocking here is correct back-pressure, not a bug. But if
        admitted branches HANG (a wedged clone/build), their siblings queue
        silently on this acquire and it looks like "the governor
        deadlocked". So we make the pile-up OBSERVABLE without changing the
        blocking behavior: if the wait exceeds `admit_timeout_s()`, emit ONE
        loud WARNING (with the in-flight count) and then keep waiting.

        Fail-open: any error setting up the watchdog degrades to a plain
        `await self._sem.acquire()` so observability can never break
        admission. A cancel propagates (the acquire cleans up its own
        permit) so the caller can release nothing-was-taken safely.
        """
        try:
            timeout = admit_timeout_s()
        except Exception as e:  # noqa: BLE001 — watchdog must never break acquire
            _log.debug("parallel_governor.sem_watchdog_disabled",
                       gate=self._name, error=str(e)[:80])
            await self._sem.acquire()
            return
        # Run the (unbounded) acquire as a task so we can time-box only our
        # OWN wait on it — the acquire itself is never cancelled by the
        # watchdog, so the permit is never lost to observability.
        acquire_task = asyncio.ensure_future(self._sem.acquire())
        try:
            try:
                await asyncio.wait_for(asyncio.shield(acquire_task), timeout)
                return
            except asyncio.TimeoutError:
                # Still queued after `timeout`: the loud, once-per-branch
                # signal that siblings are piling up behind hung in-flight
                # branches. Does NOT change blocking behavior — keep waiting.
                _log.warning(
                    "parallel_governor.sem_wait_exceeded",
                    gate=self._name,
                    waited_s=round(timeout, 1),
                    in_flight=self._running,
                    effective_cap=self._effective_cap,
                )
                await acquire_task
        except BaseException:
            # We were cancelled (or the wait errored) while the inner acquire
            # may still be pending OR may have just won the permit. Reconcile
            # so a permit is never leaked, then propagate the cancel/error.
            self._reconcile_orphan_acquire(acquire_task)
            raise

    def _reconcile_orphan_acquire(self, acquire_task: "asyncio.Future") -> None:
        """Our wait on `acquire_task` ended abnormally. If the task already
        acquired a permit, hand it back (nobody will hold it); otherwise
        cancel it. Never raises."""
        if acquire_task.done():
            if not acquire_task.cancelled() and acquire_task.exception() is None:
                # Permit was granted but our branch is going away → release.
                self._sem.release()
            return
        acquire_task.cancel()

    def _release_admission(self) -> None:
        if self._running > 0:
            self._running -= 1


class _AdmitContext:
    """Async context manager returned by MemoryGovernor.admit().

    Enter = acquire the bounded semaphore + gate on memory. Exit =
    release the semaphore. Kept as a class (not @asynccontextmanager) so
    a memory-gate error can never leak an unreleased semaphore permit —
    the semaphore is acquired first and released in a guaranteed finally
    via __aexit__.
    """

    def __init__(self, gov: MemoryGovernor):
        self._gov = gov
        self._sem_held = False
        self._admitted = False

    async def __aenter__(self) -> "MemoryGovernor":
        running_before = self._gov._running
        await self._gov._acquire_sem()
        self._sem_held = True
        try:
            await self._gov._acquire_admission()
            self._admitted = True
        except BaseException as e:  # noqa: BLE001
            # CancelledError is a BaseException on py3.12 — if the branch
            # is cancelled while waiting at the gate, Python skips
            # __aexit__ entirely (it's only called when __aenter__
            # RETURNS). So we MUST release the already-acquired semaphore
            # permit here or it leaks forever (siblings then queue behind
            # a permit no branch holds). Also undo any `_running` bump
            # `_acquire_admission` may have made before it raised. Then
            # re-raise: propagating the cancel is correct — we must NOT
            # swallow it and run heavy work after a cancel.
            if not isinstance(e, Exception):
                # BaseException (CancelledError / KeyboardInterrupt /
                # SystemExit): fully undo and propagate — never run the body.
                if self._gov._running > running_before:
                    self._gov._running = running_before
                if self._sem_held:
                    self._gov._sem.release()
                    self._sem_held = False
                raise
            # A plain Exception in the memory gate → fail OPEN (today's
            # never-block guarantee). We still hold the semaphore permit
            # (concurrency bounded by the cap); count this branch as
            # running so the peer accounting stays balanced with the
            # decrement in __aexit__.
            _log.warning("parallel_governor.gate_error_fail_open",
                         gate=self._gov._name, error=str(e)[:160])
            self._gov._running += 1
            self._admitted = True
        return self._gov

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        if self._admitted:
            self._gov._release_admission()
            self._admitted = False
        if self._sem_held:
            self._gov._sem.release()
            self._sem_held = False
        return False  # never suppress the wrapped exception
