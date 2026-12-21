"""
test_worker_deadman.py — the worker self-restart deadman (2026-08-05).

When the arq consumer's asyncio loop wedges but the process stays alive, Docker's
`restart: unless-stopped` never fires. An independent OS thread force-exits on a
stale heartbeat so the container restarts. These cover the pure decision + the
env knobs (the thread + os._exit itself are not unit-tested).
"""
from __future__ import annotations

import importlib

w = importlib.import_module("job_queue.worker")


def test_should_exit_only_past_threshold():
    # gap = now - last
    assert w._deadman_should_exit(1000.0, 1000.0 + 241, 240) is True
    assert w._deadman_should_exit(1000.0, 1000.0 + 240, 240) is False
    assert w._deadman_should_exit(1000.0, 1000.0 + 30, 240) is False


def test_enabled_default_on(monkeypatch):
    assert w._deadman_enabled() is True


def test_threshold_default_and_floor(monkeypatch):
    monkeypatch.delenv("SQ_WORKER_DEADMAN_SEC", raising=False)
    assert w._deadman_threshold_sec() == 240
    monkeypatch.setenv("SQ_WORKER_DEADMAN_SEC", "600")
    assert w._deadman_threshold_sec() == 600
    monkeypatch.setenv("SQ_WORKER_DEADMAN_SEC", "10")  # below floor
    assert w._deadman_threshold_sec() == 120
    monkeypatch.setenv("SQ_WORKER_DEADMAN_SEC", "garbage")
    assert w._deadman_threshold_sec() == 240
