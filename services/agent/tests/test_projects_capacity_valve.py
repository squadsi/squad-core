"""2026-11-01 projects capacity: 2 parallel steps on different repos, memory valve → 1."""
from pathlib import Path

import pytest

from initiatives import capacity_valve as cv
from initiatives.execution import select_for_dispatch

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.delenv("SQ_PROJECTS_VALVE_MIN_MEM_MB", raising=False)
    monkeypatch.delenv("SQ_PROJECTS_VALVE_HOLD_S", raising=False)
    cv._reset_for_tests()
    yield
    cv._reset_for_tests()


def _cap(configured=2, mem=4000.0, events=None, now=1000.0, sink=None):
    sink = sink if sink is not None else []
    return cv.effective_cap(configured, now=now, mem_reader=lambda: mem,
                            events_reader=lambda: events,
                            upsert=lambda *a, **k: sink.append((a, k)))


def test_plenty_of_memory_keeps_two():
    assert _cap() == (2, "")


def test_low_host_memory_drops_to_one_and_reports_once():
    sink = []
    cap, why = _cap(mem=1100.0, sink=sink)
    assert cap == 1 and "MemAvailable 1100" in why
    assert len(sink) == 1 and sink[0][1]["fingerprint"] == cv.FINGERPRINT
    cap, _ = _cap(mem=1000.0, now=1100.0, sink=sink)
    assert cap == 1 and len(sink) == 1  # same hold window → one Ops item


def test_hold_then_release():
    _cap(mem=1100.0, now=1000.0)
    assert _cap(mem=4000.0, now=1500.0) == (1, "holding: host MemAvailable 1100 MB < 1229 MB")
    assert _cap(mem=4000.0, now=1000.0 + 1801) == (2, "")


def test_builder_memory_events_rise_drops_to_one():
    assert _cap(events={"max": 5, "oom": 0, "oom_kill": 0})[0] == 2  # baseline
    cap, why = _cap(events={"max": 9, "oom": 0, "oom_kill": 1}, now=1300.0)
    assert cap == 1 and "max+4" in why and "oom_kill+1" in why


def test_builder_restart_counter_reset_is_not_a_trip():
    _cap(events={"max": 50, "oom": 0, "oom_kill": 0})
    assert _cap(events={"max": 0, "oom": 0, "oom_kill": 0}, now=1300.0)[0] == 2


def test_unreadable_signals_fail_open():
    assert _cap(mem=None, events=None) == (2, "")


def test_two_steps_never_share_a_repo():
    specs = [{"id": 1, "title": "a", "repo": "o/app", "status": "planned"},
             {"id": 2, "title": "b", "repo": "o/app", "status": "planned"},
             {"id": 3, "title": "c", "repo": "o/v1", "status": "planned"}]
    picked, reason = select_for_dispatch(specs, merged=set(), cap=2)
    assert reason == "ok" and sorted(p["repo"] for p in picked) == ["o/app", "o/v1"]
    specs[0]["status"] = "executing"
    picked, _ = select_for_dispatch(specs, merged=set(), cap=2)
    assert [p["id"] for p in picked] == [3]


