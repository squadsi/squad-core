"""tests/test_finalize_union_empty_completion.py — finalize's DB-completeness
union pass must carry commit_sha + no_diff from the DB row (2026-08-17,
empty_completion sibling of #397).

The union pass (spec_pipeline_v2 ~7094) rebuilds a milestone-result dict from
the DB when the milestone is missing from the in-memory tracker (resumed run,
planner-stage failure, heal re-drive). Pre-fix it carried only pr_url+branch,
so a LOADED milestone looked artifact-less downstream:

  * empty_completion_guard.scan flagged it `unjustified_empty` → the terminal
    state was wrongly downgraded completed→partial_success and the customer got
    the false "⚠️ Marked partial — finished without any actual change" warning.
  * a genuine no-change (data.no_diff=true) rendered as if it were empty too.

The fix's no_diff copy must ALSO be gated on the row being ok: milestones.data
is merge-only jsonb (update_milestone_status: `data = data || …`), so a FAILED
milestone can carry a stale no_diff=true from an earlier no-change attempt.
Copying that onto an ok=False union row makes _format_final_summary (which
buckets on no_diff BEFORE ok) render the failure as "no changes were needed" —
masking the exact dropped-failure the union pass exists to surface.

Drives the REAL `_finalize_per_todo_pipeline_v2_body` end-to-end through the
scenario harness in test_spec_pipeline_v2 (FakeDB + mocked seams — the mocked
`list_milestones_for_spec` returns every FakeDB milestone row, so a seeded row
absent from the in-memory results is injected by the union pass itself).
"""
from __future__ import annotations

import asyncio

import pytest

from tests import test_spec_pipeline_v2 as harness
from v2.orchestration import spec_pipeline as _real_sp


@pytest.fixture(autouse=True)
def _legacy_inprocess_finalize(monkeypatch):
    pass


# Grab the REAL renderer at import time (before any _setup_test / capture
# patches replace the module attribute — `ctx["v2"]._sp` IS this module).
_REAL_FORMAT_FINAL_SUMMARY = _real_sp._format_final_summary

# _setup_test patches these attributes on the REAL spec_pipeline module (plus
# the v2.orchestration.session_manager package attribute) and never restores
# them. conftest's autouse isolation restores sys.modules ENTRIES only, not
# module ATTRIBUTES — running the harness under pytest without this fixture
# leaks mocks into every alphabetically-later test file (test_h1_retry_
# telemetry, test_terminal_write_guarantee, …). Snapshot + restore per test.
_SP_PATCHED_ATTRS = (
    "_analyze_todo", "_write_todo_analysis", "_plan_milestone",
    "_write_milestone_plan", "_run_one_serial_todo",
    "_format_final_summary", "get_milestone", "update_milestone_status",
    "_ensure_milestone", "_load_projects_json",
    "STATE_FAILED", "STATE_COMPLETED", "STATE_EXECUTING_PARALLEL",
    "STATE_AWAITING_PREVIEW_APPROVAL",
)

_MISSING = object()


@pytest.fixture(autouse=True)
def _restore_spec_pipeline_attrs():
    import v2.orchestration as _pkg
    saved = {n: getattr(_real_sp, n, _MISSING) for n in _SP_PATCHED_ATTRS}
    saved_sm = getattr(_pkg, "session_manager", _MISSING)
    try:
        yield
    finally:
        for n, v in saved.items():
            if v is _MISSING:
                if hasattr(_real_sp, n):
                    delattr(_real_sp, n)
            else:
                setattr(_real_sp, n, v)
        if saved_sm is _MISSING:
            if hasattr(_pkg, "session_manager"):
                delattr(_pkg, "session_manager")
        else:
            _pkg.session_manager = saved_sm


_LOADED_SHA = "deadbeefcafe1234"


def _ctx():
    """One approved todo (m1, real PR) — the union-pass milestone is seeded
    separately and never runs in-memory."""
    ctx = harness._setup_test(
        todo_specs=[
            {"id": "t1", "description": "do thing on A",
             "milestones": [("pA", "m1")]},
        ],
        project_names={"pA": "ProjectA", "pZ": "LoadedProj"},
        milestone_outcomes={
            "m1": {"ok": True, "branch": "feat/A-t1",
                   "files_changed": ["a.py"]},
        },
        reply_intents=[{"intent": "approved", "feedback": ""}],
    )

    # The shared harness's fake_plan_milestone signature has drifted from the
    # driver (the driver now passes merged_analysis= and may grow more
    # kwargs) — a stale mock crashes planning and the whole todo fails.
    # Patch a kwargs-tolerant version here without touching the shared file.
    async def _plan_ok(*, milestone, **_kw):
        return {
            "ok": True, "plan_text": f"plan for {milestone['id']}",
            "error": "", "no_diff": False, "ask_user": False,
            "blocked": False, "no_diff_reason": "",
            "ask_user_question": "", "blocked_reason": "",
        }
    ctx["v2"]._sp._plan_milestone = _plan_ok
    return ctx


def _seed_loaded_milestone(ctx, *, status: str, commit_sha: str, data: dict):
    """Seed a DB-only milestone (terminal, NOT in the in-memory tracker).
    A todo row is required so the finalize gate's milestones→todos→spec
    join sees it; it is NOT in approved_todos, so the driver never runs
    it — only the union pass can bring it into the results."""
    fdb = ctx["fake_db"]
    fdb.todos["t9"] = {
        "id": "t9", "spec_id": "spec-1",
        "description": "work loaded on an earlier run",
        "title": "loaded earlier", "project_ids": ["pZ"],
        "data": {}, "acceptance": "",
    }
    fdb.milestones["m9"] = {
        "id": "m9", "todo_id": "t9", "project_id": "pZ",
        "status": status, "plan": "",
        "pr_url": "", "pr_branch": "",
        "commit_sha": commit_sha,
        "data": data,
        "original_text": "work loaded on an earlier run",
        "title": "loaded earlier",
    }


def _capture_summary_results(ctx) -> list:
    """Swap the (already-mocked) final-summary renderer for one that stashes
    the exact all_ms_results list finalize hands it — i.e. the list AFTER the
    union pass. This is the same list the empty-completion guard + terminal-
    state derivation consume."""
    captured: list = []

    def _fake_summary(results, unverified=False, contract_drift=None, build_gate=None):
        captured.append([dict(r) for r in results])
        ok = sum(1 for r in results if r.get("ok"))
        return (f"Final: {ok} succeeded, {len(results) - ok} failed "
                f"across {len(results)} milestone(s).")

    ctx["v2"]._sp._format_final_summary = _fake_summary
    return captured


async def _drive(ctx):
    v2 = ctx["v2"]
    await v2.run_per_todo_pipeline_serial_v2(
        session=ctx["session"], spec=ctx["spec"],
        approved_todos=ctx["approved_todos"], wa_send=ctx["wa_send"],
    )
    await v2.on_preview_reply_v2(
        session=ctx["fake_db"].sessions["sess-1"], text="✅",
        wa_send=ctx["wa_send"], channel="slack", chat_id="+1555-test",
    )
    await asyncio.sleep(0.05)


def _union_row(captured: list, mid: str = "m9") -> dict:
    assert captured, "final summary never rendered — finalize didn't complete"
    rows = [r for r in captured[-1] if r.get("milestone_id") == mid]
    assert rows, (
        f"milestone {mid} missing from final results — the union pass "
        f"did not inject the DB-only row"
    )
    return rows[0]
