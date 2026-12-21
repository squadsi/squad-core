"""test_parallel_governor.py — memory-aware parallel-execution governor.

Covers (2026-09-30 OOM-wedge fix):
  * available_memory_mb() layered reader precedence (cgroup v2 → v1 →
    /proc/meminfo → psutil → None) via injected readers.
  * should_admit() floor / hard-floor / normal / fail-open decisions.
  * MemoryGovernor serialize-under-pressure behavior.
  * Fail-open: unreadable memory / reader exception / admit timeout all
    behave like a plain semaphore and never hard-block.
  * The governor never admits beyond the effective cap.
"""
from __future__ import annotations

import asyncio

import pytest

import v2.parallel_governor as g

# ─────────────────────────────────────────────────────────────────────
# available_memory_mb — reader precedence + fail-open
# ─────────────────────────────────────────────────────────────────────

def test_available_prefers_cgroup_v2():
    got = g.available_memory_mb(
        cgroup_v2=lambda: 1234.0,
        cgroup_v1=lambda: 9999.0,
        meminfo=lambda: 8888.0,
        psutil_reader=lambda: 7777.0,
    )
    assert got == 1234.0


def test_available_falls_through_to_cgroup_v1():
    got = g.available_memory_mb(
        cgroup_v2=lambda: None,
        cgroup_v1=lambda: 555.0,
        meminfo=lambda: 8888.0,
        psutil_reader=lambda: 7777.0,
    )
    assert got == 555.0


def test_available_falls_through_to_meminfo():
    got = g.available_memory_mb(
        cgroup_v2=lambda: None,
        cgroup_v1=lambda: None,
        meminfo=lambda: 2048.0,
        psutil_reader=lambda: 7777.0,
    )
    assert got == 2048.0


def test_available_falls_through_to_psutil():
    got = g.available_memory_mb(
        cgroup_v2=lambda: None,
        cgroup_v1=lambda: None,
        meminfo=lambda: None,
        psutil_reader=lambda: 4096.0,
    )
    assert got == 4096.0


def test_available_all_none_returns_none():
    got = g.available_memory_mb(
        cgroup_v2=lambda: None,
        cgroup_v1=lambda: None,
        meminfo=lambda: None,
        psutil_reader=lambda: None,
    )
    assert got is None


def test_available_reader_exception_is_swallowed_falls_through():
    def boom():
        raise RuntimeError("reader exploded")
    got = g.available_memory_mb(
        cgroup_v2=boom,
        cgroup_v1=lambda: 321.0,
        meminfo=lambda: None,
        psutil_reader=lambda: None,
    )
    assert got == 321.0


# ─────────────────────────────────────────────────────────────────────
# Individual readers — parse cgroup / meminfo strings via injected file
# ─────────────────────────────────────────────────────────────────────

def test_read_cgroup_v2_computes_available():
    files = {
        "/sys/fs/cgroup/memory.max": str(8 * 1024 * 1024 * 1024),      # 8 GiB
        "/sys/fs/cgroup/memory.current": str(6 * 1024 * 1024 * 1024),  # 6 GiB
    }
    got = g.read_cgroup_v2(read_file=lambda p: files.get(p))
    # 2 GiB available
    assert got == pytest.approx(2048.0, rel=1e-3)


def test_read_cgroup_v2_unlimited_returns_none():
    files = {
        "/sys/fs/cgroup/memory.max": "max",
        "/sys/fs/cgroup/memory.current": "123",
    }
    assert g.read_cgroup_v2(read_file=lambda p: files.get(p)) is None


def test_read_cgroup_v2_missing_file_returns_none():
    assert g.read_cgroup_v2(read_file=lambda p: None) is None


def test_read_cgroup_v1_computes_available():
    files = {
        "/sys/fs/cgroup/memory/memory.limit_in_bytes": str(4 * 1024 * 1024 * 1024),
        "/sys/fs/cgroup/memory/memory.usage_in_bytes": str(1 * 1024 * 1024 * 1024),
    }
    got = g.read_cgroup_v1(read_file=lambda p: files.get(p))
    assert got == pytest.approx(3072.0, rel=1e-3)


def test_read_cgroup_v1_unlimited_sentinel_returns_none():
    files = {
        "/sys/fs/cgroup/memory/memory.limit_in_bytes": str(1 << 63),
        "/sys/fs/cgroup/memory/memory.usage_in_bytes": "100",
    }
    assert g.read_cgroup_v1(read_file=lambda p: files.get(p)) is None


def test_read_proc_meminfo_parses_memavailable():
    raw = (
        "MemTotal:       16384000 kB\n"
        "MemFree:         1000000 kB\n"
        "MemAvailable:    2097152 kB\n"   # 2 GiB
        "Buffers:          200000 kB\n"
    )
    got = g.read_proc_meminfo(read_file=lambda p: raw)
    assert got == pytest.approx(2048.0, rel=1e-3)


def test_read_proc_meminfo_no_memavailable_returns_none():
    raw = "MemTotal: 100 kB\nMemFree: 50 kB\n"
    assert g.read_proc_meminfo(read_file=lambda p: raw) is None


# ─────────────────────────────────────────────────────────────────────
# should_admit — floor / hard / normal / fail-open
# ─────────────────────────────────────────────────────────────────────

def test_should_admit_none_signal_fails_open_to_cap():
    # No memory signal → behave like a plain semaphore(cap).
    assert g.should_admit(None, 0, 4) is True
    assert g.should_admit(None, 3, 4) is True
    assert g.should_admit(None, 4, 4) is False   # at cap
    assert g.should_admit(None, 5, 4) is False


def test_should_admit_healthy_uses_cap():
    # Plenty of memory (above floor) → cap governs.
    assert g.should_admit(4000, 0, 4, floor_mb=1500, hard_mb=800) is True
    assert g.should_admit(4000, 3, 4, floor_mb=1500, hard_mb=800) is True
    assert g.should_admit(4000, 4, 4, floor_mb=1500, hard_mb=800) is False


def test_should_admit_below_soft_floor_throttles_to_small_n():
    # Below soft floor (but at/above hard) → throttle to a small N
    # (_SOFT_FLOOR_MAX_INFLIGHT == 2), a mild slowdown — NOT a full stop.
    # This is what makes the hard floor a distinct, stricter knob.
    assert g._SOFT_FLOOR_MAX_INFLIGHT == 2
    assert g.should_admit(1000, 0, 4, floor_mb=1500, hard_mb=800) is True
    assert g.should_admit(1000, 1, 4, floor_mb=1500, hard_mb=800) is True   # 2nd ok
    assert g.should_admit(1000, 2, 4, floor_mb=1500, hard_mb=800) is False  # 3rd held
    assert g.should_admit(1000, 3, 4, floor_mb=1500, hard_mb=800) is False


def test_should_admit_below_soft_floor_never_exceeds_small_caller_cap():
    # The throttle N is clamped to the caller's cap — cap==1 never admits 2.
    assert g.should_admit(1000, 0, 1, floor_mb=1500, hard_mb=800) is True
    assert g.should_admit(1000, 1, 1, floor_mb=1500, hard_mb=800) is False


def test_should_admit_below_hard_floor_holds_all_but_first():
    # Below the (stricter) hard floor → admit at most ONE. The first
    # branch (in_flight == 0) can still make progress so we never
    # hard-block; the SECOND is held here even though the soft floor
    # would have allowed it — proving the two floors are DISTINCT.
    assert g.should_admit(500, 0, 4, floor_mb=1500, hard_mb=800) is True
    assert g.should_admit(500, 1, 4, floor_mb=1500, hard_mb=800) is False
    assert g.should_admit(500, 2, 4, floor_mb=1500, hard_mb=800) is False


def test_should_admit_never_exceeds_cap_even_healthy():
    # Governor never admits beyond the cap regardless of memory.
    assert g.should_admit(100000, 10, 4, floor_mb=1500, hard_mb=800) is False


# ─────────────────────────────────────────────────────────────────────
# MemoryGovernor — effective cap clamping
# ─────────────────────────────────────────────────────────────────────

def test_governor_clamps_cap_to_max_branches(monkeypatch):
    monkeypatch.setenv("SQ_PARALLEL_MAX_BRANCHES", "3")
    gov = g.MemoryGovernor(cap=10)
    assert gov.effective_cap == 3


def test_governor_respects_smaller_caller_cap(monkeypatch):
    monkeypatch.setenv("SQ_PARALLEL_MAX_BRANCHES", "8")
    gov = g.MemoryGovernor(cap=2)
    assert gov.effective_cap == 2   # never raises the caller's cap


# ─────────────────────────────────────────────────────────────────────
# MemoryGovernor — concurrency under pressure (async)
# ─────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_governor_throttles_below_soft_floor(monkeypatch):
    """Below the SOFT floor (above the hard floor), the governor throttles
    to a small N (2) — a mild slowdown, not a full stop — even though the
    cap allows more."""
    monkeypatch.setenv("SQ_PARALLEL_MAX_BRANCHES", "4")
    monkeypatch.setenv("SQ_PARALLEL_MEM_FLOOR_MB", "1500")
    monkeypatch.setenv("SQ_PARALLEL_MEM_HARD_MB", "800")
    monkeypatch.setenv("SQ_PARALLEL_POLL_MS", "5")
    monkeypatch.setenv("SQ_PARALLEL_ADMIT_TIMEOUT_S", "30")

    # Constant low-memory signal (below soft floor, above hard).
    gov = g.MemoryGovernor(cap=4, mem_reader=lambda: 1000.0)

    concurrent = 0
    peak = 0

    async def branch():
        nonlocal concurrent, peak
        async with gov.admit():
            concurrent += 1
            peak = max(peak, concurrent)
            await asyncio.sleep(0.02)
            concurrent -= 1

    await asyncio.gather(*[branch() for _ in range(5)])
    assert peak == 2, f"expected throttle to 2 under soft-floor pressure, got {peak}"


@pytest.mark.asyncio
async def test_governor_serializes_below_hard_floor(monkeypatch):
    """Below the HARD floor, the governor is strictly stricter than the
    soft floor — it runs heavy branches ONE AT A TIME (peak 1). This pins
    that SQ_PARALLEL_MEM_HARD_MB is a real, distinct knob (not a duplicate
    of the soft floor, which would allow 2)."""
    monkeypatch.setenv("SQ_PARALLEL_MAX_BRANCHES", "4")
    monkeypatch.setenv("SQ_PARALLEL_MEM_FLOOR_MB", "1500")
    monkeypatch.setenv("SQ_PARALLEL_MEM_HARD_MB", "800")
    monkeypatch.setenv("SQ_PARALLEL_POLL_MS", "5")
    monkeypatch.setenv("SQ_PARALLEL_ADMIT_TIMEOUT_S", "30")

    # Constant memory signal BELOW the hard floor.
    gov = g.MemoryGovernor(cap=4, mem_reader=lambda: 500.0)

    concurrent = 0
    peak = 0

    async def branch():
        nonlocal concurrent, peak
        async with gov.admit():
            concurrent += 1
            peak = max(peak, concurrent)
            await asyncio.sleep(0.02)
            concurrent -= 1

    await asyncio.gather(*[branch() for _ in range(5)])
    assert peak == 1, f"expected serialized (peak 1) below hard floor, got {peak}"


@pytest.mark.asyncio
async def test_governor_full_parallel_when_healthy(monkeypatch):
    """With plenty of memory, the governor runs up to the effective cap
    in parallel."""
    monkeypatch.setenv("SQ_PARALLEL_MAX_BRANCHES", "4")
    monkeypatch.setenv("SQ_PARALLEL_MEM_FLOOR_MB", "1500")
    gov = g.MemoryGovernor(cap=4, mem_reader=lambda: 8000.0)

    concurrent = 0
    peak = 0

    async def branch():
        nonlocal concurrent, peak
        async with gov.admit():
            concurrent += 1
            peak = max(peak, concurrent)
            await asyncio.sleep(0.02)
            concurrent -= 1

    await asyncio.gather(*[branch() for _ in range(6)])
    assert peak == 4, f"expected full cap (peak 4) when healthy, got {peak}"


@pytest.mark.asyncio
async def test_governor_never_exceeds_effective_cap(monkeypatch):
    """Even with unreadable memory (fail-open), concurrency stays bounded
    by the effective cap — never more parallel than today."""
    monkeypatch.setenv("SQ_PARALLEL_MAX_BRANCHES", "3")
    gov = g.MemoryGovernor(cap=3, mem_reader=lambda: None)  # fail-open

    concurrent = 0
    peak = 0

    async def branch():
        nonlocal concurrent, peak
        async with gov.admit():
            concurrent += 1
            peak = max(peak, concurrent)
            await asyncio.sleep(0.02)
            concurrent -= 1

    await asyncio.gather(*[branch() for _ in range(10)])
    assert peak <= 3, f"exceeded cap: peak {peak}"


@pytest.mark.asyncio
async def test_governor_cancel_at_gate_does_not_leak_permit(monkeypatch):
    """P2 regression: cancelling a branch while it WAITS at the memory gate
    must fully restore the semaphore permit AND `_running` — no leak.

    Before the fix, __aenter__ acquired the semaphore then awaited the
    admission wait; a CancelledError there (a BaseException on py3.12) was
    not caught, __aexit__ was skipped, and the permit was never released
    (`_sem._value` stuck 1-below cap, siblings queued behind a phantom
    permit forever)."""
    monkeypatch.setenv("SQ_PARALLEL_MAX_BRANCHES", "4")
    monkeypatch.setenv("SQ_PARALLEL_MEM_HARD_MB", "800")
    monkeypatch.setenv("SQ_PARALLEL_POLL_MS", "5")
    monkeypatch.setenv("SQ_PARALLEL_ADMIT_TIMEOUT_S", "600")  # long → it WILL wait

    # Permanently below the hard floor → with a peer already in flight, a
    # new branch HOLDS at the gate (polling). We cancel it while it holds.
    gov = g.MemoryGovernor(cap=4, mem_reader=lambda: 100.0)
    cap = gov.effective_cap
    assert gov._sem._value == cap  # full permits at rest

    # Branch A: admits (in_flight 0 → passes hard-floor gate) and parks so
    # it stays in flight, keeping the gate closed for a second branch.
    a_admitted = asyncio.Event()
    release_a = asyncio.Event()

    async def branch_a():
        async with gov.admit():
            a_admitted.set()
            await release_a.wait()

    task_a = asyncio.create_task(branch_a())
    await asyncio.wait_for(a_admitted.wait(), timeout=2)
    assert gov.in_flight == 1
    assert gov._sem._value == cap - 1  # A holds one permit

    # Branch B: will acquire a permit then HOLD at the memory gate (peer in
    # flight below hard floor → not admitted). Give it time to reach the wait.
    async def branch_b():
        async with gov.admit():
            await asyncio.sleep(0)

    task_b = asyncio.create_task(branch_b())
    await asyncio.sleep(0.05)  # let B acquire the permit and start polling
    assert gov._sem._value == cap - 2, "B should be holding a permit at the gate"
    assert gov.in_flight == 1, "B must not count as running while it waits"

    # Cancel B while it waits at the gate.
    task_b.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task_b

    # The permit B held must be returned, and _running must be unchanged.
    assert gov._sem._value == cap - 1, (
        f"permit leaked on cancel: _sem._value={gov._sem._value}, expected {cap - 1}")
    assert gov.in_flight == 1, f"_running leaked on cancel: {gov.in_flight}"

    # Release A → everything drains back to a clean full-permit state.
    release_a.set()
    await asyncio.wait_for(task_a, timeout=2)
    assert gov._sem._value == cap, f"permits not fully restored: {gov._sem._value}"
    assert gov.in_flight == 0


@pytest.mark.asyncio
async def test_governor_sem_wait_exceeded_warns_without_changing_blocking(monkeypatch):
    """P2b: when a branch queues on the concurrency semaphore longer than
    admit_timeout_s(), emit ONE loud WARNING (sem_wait_exceeded) so a hung
    pile-up is diagnosable — WITHOUT changing the (correct) blocking
    behavior: the queued branch still runs only once a permit frees."""
    monkeypatch.setenv("SQ_PARALLEL_MAX_BRANCHES", "1")   # effective cap 1
    monkeypatch.setenv("SQ_PARALLEL_ADMIT_TIMEOUT_S", "1")  # short watchdog
    monkeypatch.setenv("SQ_PARALLEL_POLL_MS", "5")

    warnings: list[tuple] = []
    orig_warning = g._log.warning

    def _capture(event, *a, **kw):
        warnings.append((event, kw))
        return orig_warning(event, *a, **kw)

    monkeypatch.setattr(g._log, "warning", _capture)

    # Healthy memory → no memory-gate holding; the ONLY wait is the
    # semaphore itself (cap 1), so branch B queues behind A's permit.
    gov = g.MemoryGovernor(cap=1, mem_reader=lambda: 8000.0)

    a_in = asyncio.Event()
    release_a = asyncio.Event()
    b_ran = asyncio.Event()

    async def branch_a():
        async with gov.admit():
            a_in.set()
            await release_a.wait()

    async def branch_b():
        async with gov.admit():
            b_ran.set()

    task_a = asyncio.create_task(branch_a())
    await asyncio.wait_for(a_in.wait(), timeout=2)
    task_b = asyncio.create_task(branch_b())

    # B waits on the (held) semaphore > admit_timeout_s(1s) → warning fires.
    await asyncio.sleep(1.3)
    assert not b_ran.is_set(), "B must STILL be blocked — behavior unchanged"
    assert any(ev == "parallel_governor.sem_wait_exceeded" for ev, _ in warnings), (
        f"expected a loud sem_wait_exceeded warning; got {[e for e,_ in warnings]}")
    # The warning must carry the in-flight count for triage.
    payload = next(kw for ev, kw in warnings
                   if ev == "parallel_governor.sem_wait_exceeded")
    assert payload.get("in_flight") == 1

    # Blocking behavior intact: B runs only once A releases its permit.
    release_a.set()
    await asyncio.wait_for(task_a, timeout=2)
    await asyncio.wait_for(b_ran.wait(), timeout=2)
    await asyncio.wait_for(task_b, timeout=2)
    assert gov.in_flight == 0


@pytest.mark.asyncio
async def test_governor_fails_open_on_timeout(monkeypatch):
    """Under the hard floor with peers in flight, a branch would be held
    — but the bounded admit timeout must fail OPEN and admit it, never
    hard-block forever."""
    monkeypatch.setenv("SQ_PARALLEL_MAX_BRANCHES", "4")
    monkeypatch.setenv("SQ_PARALLEL_MEM_HARD_MB", "800")
    monkeypatch.setenv("SQ_PARALLEL_ADMIT_TIMEOUT_S", "1")
    monkeypatch.setenv("SQ_PARALLEL_POLL_MS", "5")

    # Permanently below the hard floor → without a timeout, branches 2..N
    # would wait forever. The timeout must let them all through.
    gov = g.MemoryGovernor(cap=4, mem_reader=lambda: 100.0)

    done = 0

    async def branch():
        nonlocal done
        async with gov.admit():
            await asyncio.sleep(0.01)
            done += 1

    # Must complete (not hang) within a generous bound.
    await asyncio.wait_for(
        asyncio.gather(*[branch() for _ in range(3)]), timeout=10
    )
    assert done == 3


@pytest.mark.asyncio
async def test_governor_reader_exception_fails_open(monkeypatch):
    """A memory reader that raises must not break admission — the branch
    runs anyway (fail-open)."""
    monkeypatch.setenv("SQ_PARALLEL_MAX_BRANCHES", "4")

    def boom():
        raise RuntimeError("mem read blew up")

    gov = g.MemoryGovernor(cap=4, mem_reader=boom)

    ran = False

    async def branch():
        nonlocal ran
        async with gov.admit():
            ran = True

    await asyncio.wait_for(branch(), timeout=5)
    assert ran is True


@pytest.mark.asyncio
async def test_governor_releases_permit_on_exception(monkeypatch):
    """If the wrapped body raises, the permit is released (in_flight back
    to 0) so a later branch isn't starved by a leaked permit."""
    monkeypatch.setenv("SQ_PARALLEL_MAX_BRANCHES", "2")
    gov = g.MemoryGovernor(cap=2, mem_reader=lambda: 8000.0)

    with pytest.raises(ValueError):
        async with gov.admit():
            raise ValueError("boom")

    assert gov.in_flight == 0
    # A subsequent admit still works.
    async with gov.admit():
        assert gov.in_flight == 1
    assert gov.in_flight == 0
