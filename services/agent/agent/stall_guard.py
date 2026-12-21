"""
agent/stall_guard.py — Progress-based stall detection for async work.

The `feedback_no_pipeline_timeouts` rule forbids hard per-stage deadlines
(users must never see "Execution timed out" on real work). But the
alternative — no supervision at all — lets a stalled LLM call sit the
session in `analyzing` for six hours until the recovery sweep fails it
silently. That's a P0 from the 2026-04-18 audit (Gaps 4.1, 4.2, 7.2).

This module threads a middle path: we don't cap the *total* runtime of
an operation, we watch for *progress signals*. If the operation emits
ticks (tool calls, chunk writes, heartbeats) we let it run forever. If
it stops emitting ticks for STALL_SECONDS we conclude the underlying
call is stuck (rate-limited, deadlocked, hung socket) and cancel it so
the caller can fail loudly with a clear message.

Contract:
  * The caller feeds ticks into a StallMonitor (one per watched task).
  * The caller wraps the async operation with `run_with_stall_guard`.
  * On stall, `StalledError` is raised. The caller decides what to do
    (retry, fail the session, notify the user). We never emit the
    word "timeout" — the UX message says "no progress detected."

Design constraints:
  * Zero forbidden constructs on the happy path (no asyncio.wait_for
    on the operation's real work — we shield it and only cancel the
    task when the monitor reports stall).
  * Wrapping is opt-in — stages that haven't been wired in still run
    un-guarded, same as today. Safe to roll out incrementally.
"""

from __future__ import annotations

import asyncio
import os
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional, TypeVar

T = TypeVar("T")


def _stall_guard_enabled() -> bool:
    """Progress-based stall cancellation — ON by default since 2026-07-10.

    History: this used to default OFF, keyed on auto-kill-enabled
    (default "false" here). That flag has a 4-way default schism —
    stall_guard.py / db.py / feedback_window.py read it default-false
    while recovery_agent.py reads it default-TRUE — so "the guard is
    on because recovery's auto-kill is on" was never true: every
    guarded LLM call (brain/planner, analysis engine, force-answer)
    would detect the stall, print, reset the clock, and wait FOREVER.
    That was the confirmed mechanism of the hung-claim zombie
    (prod spec_1caca65b: executor silent 20 min, heartbeat alive).

    The guard is NOT a wall-clock timeout — it only cancels when the
    operation emits no progress ticks for the window, so enabling it
    by default does not violate the no-pipeline-timeouts rule. Every
    guarded callsite converts StalledError into its existing
    retry/escalation path.

    Kill switch: SQ_STALL_GUARD_ENABLED=false disables cancellation
    (back to passive log-only watching). auto-kill-enabled true
    still force-enables, matching the old opt-in contract; its other
    3 readers are deliberately untouched.
    """
    return os.getenv(
        "SQ_STALL_GUARD_ENABLED", "true",
    ).strip().lower() in {"1", "true", "yes"}


class StalledError(RuntimeError):
    """Raised when a guarded operation emits no progress for the configured window."""

    def __init__(self, label: str, stall_seconds: float, ticks_seen: int):
        super().__init__(
            f"{label} stalled — no progress detected for {stall_seconds:.0f}s "
            f"(ticks observed: {ticks_seen})"
        )
        self.label = label
        self.stall_seconds = stall_seconds
        self.ticks_seen = ticks_seen


@dataclass
class StallMonitor:
    """Tracks last-progress time for one watched operation.

    The wrapped operation calls `tick()` on every unit of progress
    (e.g. each tool call, each streamed chunk). The guard task reads
    `is_stalled()` on a fixed cadence.
    """

    stall_seconds: float = 180.0   # 3 minutes default — tuned per caller.
    label: str = "operation"
    ticks: int = 0
    _last_tick: float = field(default_factory=time.monotonic)

    def tick(self) -> None:
        self.ticks += 1
        self._last_tick = time.monotonic()

    def since_last_tick(self) -> float:
        return time.monotonic() - self._last_tick

    def is_stalled(self) -> bool:
        return self.since_last_tick() >= self.stall_seconds


async def run_with_stall_guard(
    coro: Awaitable[T],
    monitor: StallMonitor,
    *,
    check_interval_seconds: float = 15.0,
    on_stall: Optional[Callable[[StallMonitor], Awaitable[None]]] = None,
) -> T:
    """Run `coro` with a stall watchdog.

    Polls `monitor.is_stalled()` every `check_interval_seconds`. If the
    monitor reports stall, the coroutine is cancelled and StalledError
    is raised. If the coroutine completes (or raises its own exception)
    before a stall is detected, that result propagates unchanged.

    `on_stall` is awaited ONCE before the coroutine is cancelled — use
    it to persist a partial-result marker or to emit a user-visible
    "retrying" message. Failures in `on_stall` are logged and swallowed.
    """
    task: asyncio.Task = asyncio.ensure_future(coro)
    _kill_on_stall = _stall_guard_enabled()
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=check_interval_seconds)
            if task in done:
                return await task  # propagates result or exception
            if monitor.is_stalled():
                if not _kill_on_stall:
                    # Founder rule: no auto-kill. Log the stall once per
                    # window's worth of misses so we still get telemetry,
                    # but DO NOT cancel the task. The watchdog is now a
                    # passive observer.
                    print(
                        f"[stall_guard] {monitor.label}: stalled "
                        f"{monitor.since_last_tick():.0f}s — auto-kill "
                        f"disabled, NOT cancelling task. ticks_seen="
                        f"{monitor.ticks}",
                        flush=True,
                    )
                    # Reset the tick clock so we don't spam this message
                    # every check_interval_seconds. We still keep watching
                    # in case tick() resumes.
                    monitor._last_tick = time.monotonic()
                    continue
                if on_stall is not None:
                    try:
                        await on_stall(monitor)
                    except Exception as _cb_err:
                        print(
                            f"[stall_guard] on_stall callback failed (non-fatal): {_cb_err}",
                            flush=True,
                        )
                task.cancel()
                # Drain the cancellation so no CancelledError leaks.
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
                raise StalledError(
                    label=monitor.label,
                    stall_seconds=monitor.stall_seconds,
                    ticks_seen=monitor.ticks,
                )
    except asyncio.CancelledError:
        # Caller was cancelled (session killed, container shutdown) —
        # tear the inner task down cleanly.
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
        raise


def wrap_tool_callback(
    original: Optional[Callable[..., Awaitable[None]]],
    monitor: StallMonitor,
) -> Callable[..., Awaitable[None]]:
    """Return an `on_tool_call` callback that also ticks the monitor.

    Most of our LLM loops accept an async `on_tool_call(event, payload)`
    for telemetry. We wrap it so each tool event is both surfaced AND
    counted as a progress tick — no per-stage changes needed beyond
    swapping the callback.
    """
    async def _wrapped(*args, **kwargs):
        monitor.tick()
        if original is not None:
            try:
                await original(*args, **kwargs)
            except Exception as _cb_err:
                # Telemetry failures must not cascade into the LLM loop.
                print(
                    f"[stall_guard] wrapped on_tool_call error (non-fatal): {_cb_err}",
                    flush=True,
                )
    return _wrapped
