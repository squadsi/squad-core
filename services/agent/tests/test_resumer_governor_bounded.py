"""test_resumer_governor_bounded.py — the resumer's retry fan-out is now
memory-governed (2026-09-30 OOM-wedge fix).

Before: `resume_pending_retries` did `asyncio.gather(*[_dispatch_one(row)
...])` with NO concurrency bound — every candidate's full
`resume_milestone` (Claude session + repo clone + build, a HEAVY branch)
could run at once, stacking RSS and OOM-wedging the box. Now each branch
goes through `MemoryGovernor.admit()`, so under memory pressure it
serializes; healthy, it runs up to the cap; unreadable memory fails open.

These tests stub the DB-touching seams (`_scan_candidates`,
`_dispatch_one`, `_sweep_stalled_milestones`) so no live DB is needed —
they exercise ONLY the fan-out bounding.
"""
from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest

import v2.orchestration.resumer as resumer


@pytest.fixture(autouse=True)
def _stub_resumer_log(monkeypatch):
    """`resumer._log` is a stdlib `logging.Logger`; the app configures logging
    globally at startup so `_log.info("resumer.tick", **combined)` accepts the
    structured kwargs in prod, but that init isn't loaded in unit tests. These
    tests exercise the REAL `resume_pending_retries()` (to prove the governor
    wiring), which reaches that tick-log line — so stub the logger to a kwargs-
    accepting mock. Does not touch the governor's own (structlog) logger."""
    monkeypatch.setattr(resumer, "_log", MagicMock())


def _src() -> str:
    import os
    src_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "v2", "orchestration", "resumer.py",
    )
    with open(src_path, encoding="utf-8") as fh:
        return fh.read()


def test_resumer_wires_governor_around_dispatch():
    src = _src()
    assert "from v2.parallel_governor import MemoryGovernor" in src, (
        "resumer must route its retry gather through the memory governor"
    )
    assert "_gov.admit()" in src


@pytest.mark.asyncio
async def test_resumer_fanout_serializes_under_memory_pressure(monkeypatch):
    """With low memory, the resumer must run dispatches one-at-a-time even
    with several candidates queued."""
    monkeypatch.setenv("SQ_PARALLEL_MAX_BRANCHES", "5")
    monkeypatch.setenv("SQ_PARALLEL_MEM_FLOOR_MB", "1500")
    monkeypatch.setenv("SQ_PARALLEL_MEM_HARD_MB", "800")
    monkeypatch.setenv("SQ_PARALLEL_POLL_MS", "5")

    # Force the governor's memory signal below the HARD floor → true
    # serialize (one at a time). (Below the SOFT floor throttles to 2; the
    # hard floor is the stricter, distinct knob that serializes fully.)
    import v2.parallel_governor as pg
    monkeypatch.setattr(pg, "available_memory_mb", lambda **_: 500.0)

    candidates = [{"milestone_id": f"m{i}", "spec_id": f"s{i}"} for i in range(4)]
    monkeypatch.setattr(resumer, "_scan_candidates", lambda: list(candidates))
    # Skip the stall sweep (needs a DB); we only test the retry fan-out.
    monkeypatch.setattr(resumer, "_sweep_stalled_milestones",
                        lambda: {"scanned": 0, "marked_failed": 0, "errors": 0})

    concurrent = 0
    peak = 0

    async def _fake_dispatch(row):
        nonlocal concurrent, peak
        concurrent += 1
        peak = max(peak, concurrent)
        await asyncio.sleep(0.02)
        concurrent -= 1
        return "dispatched"

    monkeypatch.setattr(resumer, "_dispatch_one", _fake_dispatch)

    stats = await resumer.resume_pending_retries()
    assert stats["retry_dispatched"] == 4
    assert peak == 1, f"expected serialized dispatch under pressure, got peak {peak}"


@pytest.mark.asyncio
async def test_resumer_fanout_bounded_by_cap_when_healthy(monkeypatch):
    """Healthy memory → runs up to the effective cap, never unbounded."""
    monkeypatch.setenv("SQ_PARALLEL_MAX_BRANCHES", "2")
    monkeypatch.setenv("SQ_PARALLEL_MEM_FLOOR_MB", "1500")

    import v2.parallel_governor as pg
    monkeypatch.setattr(pg, "available_memory_mb", lambda **_: 8000.0)

    candidates = [{"milestone_id": f"m{i}", "spec_id": f"s{i}"} for i in range(6)]
    monkeypatch.setattr(resumer, "_scan_candidates", lambda: list(candidates))
    monkeypatch.setattr(resumer, "_sweep_stalled_milestones",
                        lambda: {"scanned": 0, "marked_failed": 0, "errors": 0})

    concurrent = 0
    peak = 0

    async def _fake_dispatch(row):
        nonlocal concurrent, peak
        concurrent += 1
        peak = max(peak, concurrent)
        await asyncio.sleep(0.02)
        concurrent -= 1
        return "dispatched"

    monkeypatch.setattr(resumer, "_dispatch_one", _fake_dispatch)

    stats = await resumer.resume_pending_retries()
    assert stats["retry_dispatched"] == 6
    assert peak <= 2, f"cap not enforced: peak {peak}"


@pytest.mark.asyncio
async def test_resumer_fanout_fails_open_when_memory_unreadable(monkeypatch):
    """Unreadable memory (None) → fail open: still bounded by cap, never
    hard-blocks. All candidates dispatch."""
    monkeypatch.setenv("SQ_PARALLEL_MAX_BRANCHES", "4")

    import v2.parallel_governor as pg
    monkeypatch.setattr(pg, "available_memory_mb", lambda **_: None)

    candidates = [{"milestone_id": f"m{i}", "spec_id": f"s{i}"} for i in range(3)]
    monkeypatch.setattr(resumer, "_scan_candidates", lambda: list(candidates))
    monkeypatch.setattr(resumer, "_sweep_stalled_milestones",
                        lambda: {"scanned": 0, "marked_failed": 0, "errors": 0})

    async def _fake_dispatch(row):
        await asyncio.sleep(0.005)
        return "dispatched"

    monkeypatch.setattr(resumer, "_dispatch_one", _fake_dispatch)

    stats = await asyncio.wait_for(resumer.resume_pending_retries(), timeout=10)
    assert stats["retry_dispatched"] == 3
