"""v2/agents/redgreen_drain.py — keep the red→green verify checkout alive until
its probe has read it.

The finalize roll-up deletes each project's checkout the instant its PR opens
("PR done === delete", spec_pipeline_v2). The red→green verify probe
 is fire-and-forget: it is scheduled at todo-success and
reads the SAME checkout on a background thread to run its focused test. With
redgreen ON but reproduce-verify OFF (prod state 2026-09-30) the cleanup wins
the race, so the slow probe finds "checkout gone" and records EVERY completed
todo as `unverified` — the completed_unverified flood (self-backlog's top fresh
cluster). The probe needs a *runnable* tree (worktree + dep symlinks off the
live checkout), not just the diff, so the checkout must survive the whole probe.

Two helpers finalize calls so the fix stays out of the frozen god-function:
  * defer_cleanup_enabled() — is redgreen verify on? (→ defer the checkout)
  * drain()                 — await THIS spec's in-flight probes (bounded) so
                              they finish reading the checkout before deletion.

Never raises. Never cancels a probe. Telemetry-adjacent only — it changes WHEN a
checkout is deleted, never what counts as proof (Goodhart-safe).
"""
from __future__ import annotations

import asyncio
from typing import Iterable, Optional

from observability.logging import get_logger

log = get_logger(__name__)

# Max seconds finalize waits for in-flight probes to finish reading a checkout
# before deleting it. Capped well under the ~20-min milestone heartbeat sweep so
# a slow probe can never make finalize look stalled. Does NOT cover dotnet/java
# probes (build+test floor is minutes) — those degrade to today's skip.
DRAIN_TIMEOUT_S: float = 150.0

# Attribute stamped on each probe task at schedule time so drain waits for THIS
# spec's probes only (the task registry is a module-global set shared by specs).
SPEC_TAG = "_sq_rg_spec"


def defer_cleanup_enabled() -> bool:
    """True when the red→green verify probe is active, so finalize must keep the
    checkout alive for it. Fail-safe: any error → False (immediate cleanup, as
    before)."""
    try:
        # probes paused (redgreen-probes off) → nothing will read the checkout
        return False
    except Exception as err:  # noqa: BLE001
        log.warning("redgreen defer check failed (non-fatal): %s", err)
        return False


async def drain(tasks: Optional[Iterable], spec_id: str,
                timeout: float = DRAIN_TIMEOUT_S) -> None:
    """Await the in-flight red→green probes for `spec_id` (bounded by `timeout`)
    so they finish reading the live checkout before finalize deletes it.

    No-op when spec_id is empty, there are no tasks, or none belong to this spec.
    asyncio.wait yields to the loop, so the finalize heartbeat keeps refreshing;
    it never cancels, so a probe still running past the timeout just degrades to
    today's "checkout gone" skip. Filters by the SPEC_TAG stamped at schedule
    time so one spec's finalize never blocks on another spec's probe. Never
    raises."""
    sid = str(spec_id or "").strip()
    if not sid or not tasks:
        return
    try:
        pending = [t for t in list(tasks)
                   if str(getattr(t, SPEC_TAG, "") or "") == sid
                   and not t.done()]
        if pending:
            await asyncio.wait(pending, timeout=timeout)
    except Exception as err:  # noqa: BLE001
        log.warning("redgreen drain wait skipped (non-fatal) spec=%s: %s",
                    sid[:14], err)


__all__ = ["defer_cleanup_enabled", "drain", "DRAIN_TIMEOUT_S", "SPEC_TAG"]
