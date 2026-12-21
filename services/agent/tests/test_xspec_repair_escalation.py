"""Contract-repair MODEL ESCALATION (2026-07-11 — "spend more to converge").

The finalize enforce-repair loop now escalates the model rung on each
successive re-run of the SAME drifted party, so a stubborn cross-project
contract drift gets progressively stronger models before the budget is
exhausted. This pins:

  1. `_xspec_reexecute_todo(escalate=N)` sets `_retry_priority_var` to N for
     the duration of the re-run, and RESETS it after (no leak).
  2. escalate=0 leaves the priority at its default (no escalation on pass 1).

Pure unit test: the serial executor is monkeypatched to capture the live
contextvar value; no DB / LLM / pipeline.
"""
from __future__ import annotations

import asyncio

import pytest

pytestmark = pytest.mark.unit

from v2.orchestration import spec_pipeline_v2 as V2  # noqa: E402


def _run(coro):
    return asyncio.run(coro)


def test_escalate_sets_and_resets_retry_priority(monkeypatch):
    from claude_runner import _retry_priority_var as rpv

    seen = {}

    async def _fake_serial(**kw):
        seen["priority_during_run"] = rpv.get()
        return {"diff_per_file": {"f.py": "@@ diff"}}

    monkeypatch.setattr(V2._sp, "_run_one_serial_todo", _fake_serial)
    monkeypatch.setattr(V2._sp, "get_milestone", lambda _mid: None)

    ms = {"milestone_id": "m1", "todo_idx": 0, "project_id": "p", "branch": "b"}

    # Baseline is 0 before/after.
    assert rpv.get() == 0
    out = _run(V2._xspec_reexecute_todo(
        session={}, wa_send=lambda *a, **k: None, ms=ms,
        directive="conform", total=1, all_projects={}, escalate=2))
    assert out == {"f.py": "@@ diff"}
    assert seen["priority_during_run"] == 2      # escalated inside the run
    assert rpv.get() == 0                          # reset after — no leak


def test_escalate_zero_is_no_escalation(monkeypatch):
    from claude_runner import _retry_priority_var as rpv

    seen = {}

    async def _fake_serial(**kw):
        seen["priority_during_run"] = rpv.get()
        return {"diff_per_file": {}}

    monkeypatch.setattr(V2._sp, "_run_one_serial_todo", _fake_serial)
    monkeypatch.setattr(V2._sp, "get_milestone", lambda _mid: None)

    ms = {"milestone_id": "m1", "todo_idx": 0, "project_id": "p", "branch": "b"}
    _run(V2._xspec_reexecute_todo(
        session={}, wa_send=lambda *a, **k: None, ms=ms,
        directive="conform", total=1, all_projects={}, escalate=0))
    assert seen["priority_during_run"] == 0
    assert rpv.get() == 0


def test_reexecute_never_raises_on_executor_error(monkeypatch):
    async def _boom(**kw):
        raise RuntimeError("executor blew up")

    monkeypatch.setattr(V2._sp, "_run_one_serial_todo", _boom)
    monkeypatch.setattr(V2._sp, "get_milestone", lambda _mid: None)

    ms = {"milestone_id": "m1", "todo_idx": 0, "project_id": "p", "branch": "b"}
    out = _run(V2._xspec_reexecute_todo(
        session={}, wa_send=lambda *a, **k: None, ms=ms,
        directive="conform", total=1, all_projects={}, escalate=3))
    assert out == {}   # swallowed → empty diff, never raises
    from claude_runner import _retry_priority_var as rpv
    assert rpv.get() == 0   # still reset even on the error path
