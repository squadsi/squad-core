"""Regression for 2026-05-24 (post-deploy customer-visible silence).

After the freshness gate triggered an Acme re-index, the
customer saw `atlas.start: Extracting atlas nodes from 1746 files`
and then 14 min of NO further events. Founder reported as
"is it stuck?".

Root cause: the atlas extractor emits `atlas.progress` every
SQ_ATLAS_PROGRESS_EVERY files (default 200). For 1746 files that's
only 8-9 events. A single slow file (LLM description for a large
class can take 60-90s) leaves the dashboard silent during that
window. Plus the re-index was killed during deploy before hitting
the first 200-file mark — so no progress event ever fired.

Fix (2026-05-24):
  - Default progress interval 200 → 50 (4× more events).
  - Time-based trigger: also fire if SQ_ATLAS_PROGRESS_SECS (default
    20s) has elapsed since last event, even if file count hasn't hit
    the threshold. Combined trigger means dashboard never goes silent
    for more than ~20s during atlas extraction.

These tests pin the new contract.
"""
from __future__ import annotations

import time
from typing import Any

# ── Helpers ────────────────────────────────────────────────────────────


class _FakeEvents:
    """Capture every event the extractor emits."""

    def __init__(self):
        self.events: list[tuple[str, str, dict]] = []

    def emit(self, project_id, phase=None, repo_name=None, message=None,
             details=None, level=None, error=None, **_kw):
        self.events.append((phase or "", message or "", details or {}))


def _install_fake_events(monkeypatch, fake: _FakeEvents):
    """Patch workspace.index_events.emit with the capturing fake."""
    import sys
    import types
    monkeypatch.setitem(
        sys.modules, "workspace.index_events",
        types.SimpleNamespace(emit=fake.emit),
    )


def _stub_extractors(monkeypatch):
    """No-op the per-language extractors + upsert so we can drive only
    the loop's progress-emission logic."""
    from atlas import extractors as _ex

    monkeypatch.setattr(_ex, "_extract_one", lambda _p, _t: [])
    monkeypatch.setattr(_ex, "_emit_file_node", lambda _p, _t: [])
    monkeypatch.setattr(_ex, "_emit_env_vars", lambda _p, _t: [])
    monkeypatch.setattr(_ex, "_emit_config_keys", lambda _p, _t: [])
    monkeypatch.setattr(_ex, "upsert_node", lambda *_a, **_kw: None)


# ── Default-interval tune (200 → 50) ──────────────────────────────────


def test_default_progress_interval_is_50(monkeypatch):
    """Default SQ_ATLAS_PROGRESS_EVERY was 200; 2026-05-24 lowered to 50."""
    monkeypatch.delenv("SQ_ATLAS_PROGRESS_EVERY", raising=False)
    monkeypatch.delenv("SQ_ATLAS_PROGRESS_SECS", raising=False)
    fake = _FakeEvents()
    _install_fake_events(monkeypatch, fake)
    _stub_extractors(monkeypatch)

    from atlas.extractors import extract_for_repo

    files = [(f"f{i}.cs", "x") for i in range(150)]
    extract_for_repo(
        tenant_id="t1", workspace_id="w1", project_id="p1",
        repo_name="main", files=files,
    )

    progress_events = [e for e in fake.events if e[0] == "atlas.progress"]
    # 150 files / 50 = 3 file-count-trigger events
    assert len(progress_events) >= 3, (
        f"expected ≥3 progress events at default interval=50, "
        f"got {len(progress_events)}"
    )


def test_env_override_still_works(monkeypatch):
    """Operator can still override SQ_ATLAS_PROGRESS_EVERY in incidents."""
    monkeypatch.setenv("SQ_ATLAS_PROGRESS_EVERY", "10")
    monkeypatch.setenv("SQ_ATLAS_PROGRESS_SECS", "3600")  # disable time trigger
    fake = _FakeEvents()
    _install_fake_events(monkeypatch, fake)
    _stub_extractors(monkeypatch)

    from atlas.extractors import extract_for_repo

    files = [(f"f{i}.cs", "x") for i in range(30)]
    extract_for_repo(
        tenant_id="t1", workspace_id="w1", project_id="p1",
        repo_name="main", files=files,
    )

    count_triggered = [
        e for e in fake.events
        if e[0] == "atlas.progress" and (e[2].get("trigger") == "count")
    ]
    assert len(count_triggered) == 3, (
        f"interval=10, 30 files → expected 3 count-triggered events, "
        f"got {len(count_triggered)}"
    )


# ── Time-based trigger ────────────────────────────────────────────────


def test_time_based_fires_on_slow_files(monkeypatch):
    """A single heavy file (LLM description for a big class) can take
    60-90s. The time trigger fires regardless of file-count threshold
    so the dashboard never goes silent for more than ~20s.

    Simulate by patching time.time to advance by 25s between iterations
    — file-count alone would NOT trigger (only 5 files, interval 50),
    but time trigger MUST fire after each iteration."""
    monkeypatch.setenv("SQ_ATLAS_PROGRESS_EVERY", "50")
    monkeypatch.setenv("SQ_ATLAS_PROGRESS_SECS", "20")
    fake = _FakeEvents()
    _install_fake_events(monkeypatch, fake)
    _stub_extractors(monkeypatch)

    # Mock time so each iteration "takes" 25s.
    from atlas import extractors as _ex
    _now = [1_700_000_000.0]

    def _fake_time():
        _now[0] += 25
        return _now[0]

    monkeypatch.setattr(_ex.time, "time", _fake_time)

    files = [(f"f{i}.cs", "x") for i in range(5)]
    _ex.extract_for_repo(
        tenant_id="t1", workspace_id="w1", project_id="p1",
        repo_name="main", files=files,
    )

    time_triggered = [
        e for e in fake.events
        if e[0] == "atlas.progress" and (e[2].get("trigger") == "time")
    ]
    # First time check is right after extracting the first file; clock
    # jumped +25s ≥ threshold 20s → fires. Then continues per iteration.
    assert len(time_triggered) >= 4, (
        f"5 slow files (25s each) with time interval 20s → expected ≥4 "
        f"time-triggered events, got {len(time_triggered)}"
    )


def test_time_trigger_does_not_double_fire(monkeypatch):
    """When BOTH triggers fire on the same iteration, only one event
    emits (file-count wins because it's evaluated first via OR). The
    next emission resets the timer so we don't immediately re-fire."""
    monkeypatch.setenv("SQ_ATLAS_PROGRESS_EVERY", "10")
    monkeypatch.setenv("SQ_ATLAS_PROGRESS_SECS", "5")
    fake = _FakeEvents()
    _install_fake_events(monkeypatch, fake)
    _stub_extractors(monkeypatch)

    from atlas import extractors as _ex
    _now = [1_700_000_000.0]

    def _fake_time():
        _now[0] += 1  # +1s per call, slow enough to trigger time eventually
        return _now[0]

    monkeypatch.setattr(_ex.time, "time", _fake_time)

    files = [(f"f{i}.cs", "x") for i in range(40)]
    _ex.extract_for_repo(
        tenant_id="t1", workspace_id="w1", project_id="p1",
        repo_name="main", files=files,
    )

    # Each progress event must correspond to one trigger firing. Never
    # see two progress events back-to-back with identical processed counts.
    progress_events = [e for e in fake.events if e[0] == "atlas.progress"]
    processed_counts = [e[2].get("processed") for e in progress_events]
    assert len(set(processed_counts)) == len(processed_counts), (
        "two events emitted on the same iteration — trigger reset bug"
    )


# ── Done event ────────────────────────────────────────────────────────


def test_extract_done_event_fires(monkeypatch):
    """The extractor must emit its own done-signal so the dashboard
    can transition without depending on the outer caller's
    atlas.complete event."""
    monkeypatch.delenv("SQ_ATLAS_PROGRESS_EVERY", raising=False)
    monkeypatch.delenv("SQ_ATLAS_PROGRESS_SECS", raising=False)
    fake = _FakeEvents()
    _install_fake_events(monkeypatch, fake)
    _stub_extractors(monkeypatch)

    from atlas.extractors import extract_for_repo

    files = [(f"f{i}.cs", "x") for i in range(3)]
    extract_for_repo(
        tenant_id="t1", workspace_id="w1", project_id="p1",
        repo_name="main", files=files,
    )

    done_events = [e for e in fake.events if e[0] == "atlas.extract_done"]
    assert len(done_events) == 1
    assert "total_files" in done_events[0][2]
    assert done_events[0][2]["total_files"] == 3
