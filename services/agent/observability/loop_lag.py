"""Event-loop lag probe (P0.5).

`asyncio.sleep(INTERVAL)` should wake ~INTERVAL later; the excess is
time the loop spent blocked (sync DB calls, CPU-bound work). One
background task samples that drift continuously and logs p50/p95/p99
per window, so the before/after of moving blocking calls off the loop
is measured data, not vibes — CODE_EXCELLENCE_PLAN.md P0.5's gate is
"loop-lag p99 improves measurably".

Started lazily from the first send-path call (shared._get_wa_client);
idempotent, never raises, costs one sleeping task.
"""
from __future__ import annotations

import asyncio
import time

_INTERVAL_S = 0.5
_WINDOW = 120  # samples per report ≈ one log line a minute
_started = False


def start_loop_lag_probe() -> None:
    """Idempotent; no-op outside a running event loop."""
    global _started
    if _started:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    _started = True
    loop.create_task(_probe(), name="loop_lag_probe")


async def _probe() -> None:
    from observability.logging import get_logger
    log = get_logger("observability.loop_lag")
    samples: list[float] = []
    while True:
        t0 = time.monotonic()
        await asyncio.sleep(_INTERVAL_S)
        samples.append((time.monotonic() - t0 - _INTERVAL_S) * 1000.0)
        if len(samples) < _WINDOW:
            continue
        samples.sort()
        log.info(
            "loop_lag",
            p50_ms=round(samples[len(samples) // 2], 2),
            p95_ms=round(samples[int(len(samples) * 0.95)], 2),
            p99_ms=round(samples[min(int(len(samples) * 0.99), len(samples) - 1)], 2),
            max_ms=round(samples[-1], 2),
            n=len(samples),
        )
        samples = []
