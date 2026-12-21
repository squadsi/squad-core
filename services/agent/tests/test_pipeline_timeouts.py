"""Pipeline liveness regressions (2026-07-05 audit): a hung provider on
discovery/intake must not become a multi-hour zombie.

  * discovery `agent.run()` gets a wall-clock timeout → degrade to spec-gen
  * `intake` is swept (both the restart-recovery and the periodic sweep) so a
    dead intake session is cancelled + the customer is told to re-send

Source-pins over two frozen files; behavioral driving isn't practical here.
"""
from __future__ import annotations

import pathlib

import pytest

pytestmark = pytest.mark.unit

_ROOT = pathlib.Path(__file__).resolve().parent.parent
_ORCH = (_ROOT / "v2" / "orchestration" / "spec_orchestrator.py").read_text()
_REC = (_ROOT / "v2" / "recovery_agent.py").read_text()


def test_discovery_has_wall_clock_timeout_that_degrades():
    # agent.run() must be bounded, and a timeout must fall through to spec-gen
    # (return False) rather than raise/hang.
    assert "asyncio.wait_for(" in _ORCH
    assert "DISCOVERY_TIMEOUT_S" in _ORCH
    i = _ORCH.index("asyncio.wait_for(")
    window = _ORCH[i:i + 600]
    assert "agent.run()" in window
    assert "asyncio.TimeoutError" in window
    assert "return False" in window          # degrade to spec-gen, don't hang


def test_intake_is_in_stale_timeouts():
    # was missing entirely → discovery-crash zombies were invisible
    assert '"intake":' in _REC
    i = _REC.index("STALE_TIMEOUTS = {")
    assert '"intake":' in _REC[i:i + 800]


def test_intake_swept_by_both_restart_and_periodic():
    # periodic sweep's WHERE-IN list must include intake so the rows are fetched
    i = _REC.index("WHERE state IN (")
    window = _REC[i:i + 400]
    assert "'intake'" in window and "'analyzing'" in window
    # ...and there must be a handler that cancels + notifies (appears in both
    # _recover_from_restart and _check_stale_sessions).
    assert _REC.count('state == "intake"') >= 2
    assert "Please send your task again" in _REC or "send your task again" in _REC


def test_intake_handler_cancels_not_retries():
    # intake has no checkpoint — the recovery is cancel, never a blind resume.
    i = _REC.index('state == "intake"')
    window = _REC[i:i + 700]
    assert "state='cancelled'" in window
