"""test_recovery_leader_reelection — 2026-07-10.

Zero-zombie Phase-0 item 5: recovery leader re-election.

The bug: `run_recovery_agent` attempted leader election EXACTLY ONCE
~10s after boot; a container that lost the race `return`ed permanently
and NEVER ran recovery again. If the leader container later died (and
nothing restarted), the fleet had ZERO recovery leaders — silently,
forever. Separately, renewal failures inside the monitor loop were
swallowed (`_renew_leader` returned None) so a container that LOST the
lease kept sweeping → two racing sweeps.

The fix (all inside v2/recovery_agent.py):
  - non-leader containers re-attempt `_try_acquire_leader()` every
    CHECK_INTERVAL instead of returning;
  - the leader VERIFIES its lease each tick (`_renew_leader` now
    returns bool) and demotes itself on failure — loud structured
    `recovery_leader_demoted`, stops sweeping, back to acquire mode;
  - a leaderless watchdog: no valid lease (own OR fresh foreign,
    read via `_read_leader_lease`) observed for
    >_LEADERLESS_ALERT_AFTER_S → `recovery_leaderless` error log,
    rate-limited to once per _LEADERLESS_ALERT_EVERY_S.

The loop is driven with a patched asyncio.sleep that raises _StopLoop
after N ticks; the clock is driven via the `_monotonic` seam (patching
time.monotonic itself would break the event loop). DB is never touched:
`_try_acquire_leader` / `_renew_leader` / `_read_leader_lease`, the
boot-phase recovery, and every sweep are monkeypatched. Mocking mirrors
tests/test_hung_claim_zombie.py.
"""
from __future__ import annotations

import asyncio

import pytest

from v2 import recovery_agent as ra


class _StopLoop(Exception):
    """Raised by the fake sleep to break out of the infinite loop."""


class _FakeLog:
    """Recorder standing in for observability.logging's structlog logger."""

    def __init__(self):
        self.events = []  # list of (level, event, kwargs)

    def _rec(self, level, event, **kw):
        self.events.append((level, event, kw))

    def info(self, event, **kw):
        self._rec("info", event, **kw)

    def warning(self, event, **kw):
        self._rec("warning", event, **kw)

    def error(self, event, **kw):
        self._rec("error", event, **kw)

    def named(self, event):
        return [e for e in self.events if e[1] == event]


class _Harness:
    """Wires run_recovery_agent's collaborators to scripted fakes.

    acquire_script / renew_script: per-call bool results (last value
    repeats once exhausted). Each fake-sleep tick advances the fake
    monotonic clock by CHECK_INTERVAL; the run stops after `ticks`
    loop iterations via _StopLoop.
    """

    def __init__(self, monkeypatch, *, acquire_script, renew_script,
                 lease=None, ticks=5):
        self.acquire_calls = 0
        self.renew_calls = 0
        self.boot_recoveries = 0
        self.sweep_ticks = 0
        self.lease = lease  # dict | None returned by _read_leader_lease
        self.log = _FakeLog()
        self.clock = {"t": 0.0}
        self._acquire_script = list(acquire_script)
        self._renew_script = list(renew_script)
        self._ticks = ticks
        self._sleeps = 0

        def _acquire():
            self.acquire_calls += 1
            if self._acquire_script:
                return self._acquire_script.pop(0)
            return False

        def _renew():
            self.renew_calls += 1
            if self._renew_script:
                return self._renew_script.pop(0)
            return False

        async def _boot(_wa):
            self.boot_recoveries += 1

        async def _sweep(*_a, **_k):
            pass

        async def _first_sweep(*_a, **_k):
            # _recover_stranded_milestones is the first call of the
            # sweep block — counting it counts "sweep ticks".
            self.sweep_ticks += 1

        async def _sleep(_secs):
            # The initial 10s boot delay is the first call; loop ticks
            # follow. Only loop ticks advance the clock / count down.
            self._sleeps += 1
            if self._sleeps == 1:
                return
            self.clock["t"] += ra.CHECK_INTERVAL
            if self._sleeps - 1 > self._ticks:
                raise _StopLoop()

        monkeypatch.setattr(ra, "_try_acquire_leader", _acquire)
        monkeypatch.setattr(ra, "_renew_leader", _renew)
        monkeypatch.setattr(ra, "_read_leader_lease", lambda: self.lease)
        monkeypatch.setattr(ra, "_run_boot_recovery", _boot)
        monkeypatch.setattr(ra, "_monotonic", lambda: self.clock["t"])
        monkeypatch.setattr(ra, "_recover_stranded_milestones", _first_sweep)
        for fn in (
            "_check_stale_sessions",
            "_sweep_orphan_mid_retry_stalls",
            "_recover_stuck_specs",
            "_reconcile_finalize_zombies",
            "_reconcile_pr_open_zombies",
            "_reconcile_hung_claim_zombies",
            "_sweep_failed_spec_orphan_claims",
            "_reconcile_partial_success_specs",
        ):
            monkeypatch.setattr(ra, fn, _sweep)
        monkeypatch.setattr(ra.asyncio, "sleep", _sleep)

        import observability.logging as _obs_log
        monkeypatch.setattr(_obs_log, "get_logger", lambda *_a, **_k: self.log)

    def run(self):
        with pytest.raises(_StopLoop):
            asyncio.run(ra.run_recovery_agent(lambda *a, **k: None))


# ════════════════════════════════════════════════════════════════════
# Wiring: the permanent-return and the silent renewal are gone
# ════════════════════════════════════════════════════════════════════


def test_renew_leader_returns_bool_and_verifies_via_returning():
    """_renew_leader must VERIFY the lease (UPDATE … RETURNING) — a
    silent fire-and-forget renewal is exactly the bug that let a
    lease-losing container keep sweeping."""
    import inspect

    src = inspect.getsource(ra._renew_leader)
    assert "RETURNING" in src
    assert "-> bool" in src


def test_loop_has_no_permanent_bailout_and_logs_the_new_events():
    """Pin the restructure: losing the first election no longer ends the
    coroutine, and the demote / leaderless events are wired in."""
    import inspect

    src = inspect.getsource(ra.run_recovery_agent)
    assert "skipping recovery in this worker" not in src
    assert "recovery_leader_demoted" in src
    assert "recovery_leaderless" in src
    assert "recovery_leader_acquired" in src


def test_lease_ttl_matches_acquire_steal_window():
    """The watchdog's freshness TTL must equal the steal window inside
    _try_acquire_leader ('60 seconds') or the two disagree about what a
    live leader is."""
    import inspect

    assert ra._LEASE_TTL_SECONDS == 60
    assert "INTERVAL '60 seconds'" in inspect.getsource(ra._try_acquire_leader)


# ════════════════════════════════════════════════════════════════════
# Behavior
# ════════════════════════════════════════════════════════════════════


def test_non_leader_keeps_attempting_every_tick(monkeypatch):
    """A container that loses the boot election does NOT return — it
    re-attempts acquisition on every subsequent tick."""
    h = _Harness(monkeypatch, acquire_script=[False], renew_script=[],
                 lease={"holder": "other", "fresh": True}, ticks=5)
    h.run()

    # 1 boot attempt + one per loop tick.
    assert h.acquire_calls >= 1 + 5
    assert h.sweep_ticks == 0          # never sweeps without the lease
    assert h.boot_recoveries == 0


def test_acquire_success_mid_life_starts_sweeping(monkeypatch):
    """Leader dies → this standby wins the lease mid-life → it runs the
    boot-phase recovery once and starts sweeping on subsequent ticks."""
    h = _Harness(
        monkeypatch,
        acquire_script=[False, False, True],   # boot loss, tick1 loss, tick2 win
        renew_script=[True, True, True, True],
        lease={"holder": "other", "fresh": True},
        ticks=6,
    )
    h.run()

    assert h.boot_recoveries == 1      # late leader inherits boot recovery
    assert h.sweep_ticks >= 1          # and then actually sweeps
    assert h.log.named("recovery_leader_acquired")


def test_renewal_failure_demotes_logs_stops_sweeping_reattempts(monkeypatch):
    """Boot leader whose renewal can't confirm the lease: demotes
    itself LOUDLY, stops sweeping, and goes back to acquire mode."""
    h = _Harness(
        monkeypatch,
        acquire_script=[True, False],   # boot win; post-demotion attempts fail
        renew_script=[True, False],     # tick1 ok, tick2 lease lost
        lease={"holder": "usurper", "fresh": True},
        ticks=6,
    )
    h.run()

    demoted = h.log.named("recovery_leader_demoted")
    assert len(demoted) == 1
    assert demoted[0][0] == "error"    # loud
    assert h.sweep_ticks == 1          # only the tick before demotion
    # After demotion it re-enters the race: boot attempt + ticks 3..6.
    assert h.acquire_calls >= 1 + 4
    assert h.renew_calls == 2          # renewal stops once demoted


def test_leaderless_over_5min_alerts_rate_limited(monkeypatch):
    """No valid lease anywhere (acquire fails, lease row stale): after
    >_LEADERLESS_ALERT_AFTER_S a `recovery_leaderless` error fires —
    once per _LEADERLESS_ALERT_EVERY_S, NOT on every 30s tick."""
    # 40 ticks × 30s = 1200s ⇒ alert at >300s, second at ≥+600s → exactly 2.
    h = _Harness(
        monkeypatch,
        acquire_script=[False],
        renew_script=[],
        lease={"holder": "dead-leader", "fresh": False},   # stale foreign lease
        ticks=40,
    )
    h.run()

    alerts = h.log.named("recovery_leaderless")
    assert len(alerts) == 2, f"expected rate-limited alerts, got {len(alerts)}"
    assert all(a[0] == "error" for a in alerts)
    assert alerts[0][2]["leaderless_for_s"] > ra._LEADERLESS_ALERT_AFTER_S
    assert alerts[0][2]["lease_holder"] == "dead-leader"


def test_fresh_foreign_lease_counts_as_valid_leader_no_alert(monkeypatch):
    """Two containers: the other one holds a FRESH lease. This container
    must neither sweep nor alert — a live foreign leader is a healthy
    fleet."""
    h = _Harness(
        monkeypatch,
        acquire_script=[False],
        renew_script=[],
        lease={"holder": "peer-leader", "fresh": True},
        ticks=40,                      # 1200s ≫ 300s threshold
    )
    h.run()

    assert h.sweep_ticks == 0          # only the lease holder sweeps
    assert h.log.named("recovery_leaderless") == []


def test_boot_leader_sweeps_and_boot_recovery_runs_once(monkeypatch):
    """Happy path unchanged: boot-elected leader runs boot recovery once
    then sweeps every tick while renewals confirm the lease."""
    h = _Harness(
        monkeypatch,
        acquire_script=[True],
        renew_script=[True, True, True, True, True],
        lease=None,
        ticks=5,
    )
    h.run()

    assert h.boot_recoveries == 1
    assert h.sweep_ticks == 5
    assert h.renew_calls == 5
    assert h.log.named("recovery_leader_demoted") == []
    assert h.log.named("recovery_leaderless") == []


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
