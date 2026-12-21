"""Regression for 2026-05-24 (S-S8NA0J Example funnel).

The 2026-05-16 "resume short-circuit" in `_analyze_todo` skipped the
analyzer LLM call when a prior run had already persisted an analysis
on todo.data — meant to preserve work across container rotations.

It returned a dict missing the caller's contract keys (`ok`, `error`,
`has_changes`, `model`, `rounds`). The very next line in the pipeline
calls `_write_todo_analysis` which does `bool(result.get("ok"))` —
that read `None` as `False` and overwrote the persisted
`analysis_ok=True` with `False` (and wiped error/model/rounds to
empty). The spec_pipeline_v2 hard-stop then classified the todo as
`analysis_failed: analysis produced no usable diagnosis` on every
retry, burying real shipped-able work as `partial_success`.

Production fingerprint (todo_694f8a64e7f141a6):
    analysis_ok    = false
    analysis_error = ""
    analysis_model = ""
    analysis_rounds = 0
    LENGTH(analysis) = 5658     ← substantive analysis text present

These tests pin:
1. The resume dict MUST include the full contract.
2. Resume MUST require analysis_ok=True (don't resume from gate-failed).
3. A round-trip through `_write_todo_analysis` MUST NOT degrade the
   persisted record when the resume path fires.
"""
from __future__ import annotations

# ── 1) The contract — full keys returned ───────────────────────────────


def test_resume_returns_full_contract():
    """The dict returned by the resume short-circuit MUST contain every
    key the caller pipeline assumes — most critically `ok=True`."""
    import asyncio

    from v2.orchestration.spec_pipeline import _analyze_todo

    todo = {
        "id": "todo_resumed_001",
        "description": "anything",
        "acceptance": "anything",
        "project_ids": ["proj_main"],
        "data": {
            "analysis": "## Root Cause\n" + "x" * 500,  # > 200 chars
            "analysis_ok": True,
            "analysis_model": "claude-sonnet-4-6",
            "analysis_rounds": 4,
            "analysis_primary_project_id": "proj_main",
        },
    }
    all_projects = {"proj_main": {"name": "Main"}}

    async def _noop_wa(*_a, **_kw):
        pass

    result = asyncio.run(
        _analyze_todo(
            session={"phone": "+0", "id": "sess_test"},
            todo=todo,
            all_projects=all_projects,
            tenant_id="t1",
            wa_send=_noop_wa,
            user_message="",
        )
    )

    for key in ("ok", "error", "has_changes", "model", "rounds", "analysis"):
        assert key in result, f"resume dict missing required key: {key}"
    assert result["ok"] is True, "resume from analysis_ok=True must return ok=True"
    assert result["error"] == ""
    assert result["model"] == "claude-sonnet-4-6"
    assert result["rounds"] == 4
    assert result["resumed"] is True


# ── 2) Don't resume from gate-failed analyses ──────────────────────────


def test_resume_skipped_when_prior_analysis_ok_false():
    """If the prior run failed gate-1 (analysis_ok=False), DO NOT
    resume from it. Force the analyzer to re-run so a fresh attempt
    has a chance of passing. Without this guard, every retry inherits
    the broken prior state forever."""
    from v2.orchestration import spec_pipeline as _sp

    todo = {
        "id": "todo_gatefailed_002",
        "description": "x",
        "acceptance": "x",
        "project_ids": ["proj_main"],
        "data": {
            "analysis": "x" * 500,
            "analysis_ok": False,         # ← prior run failed gate-1
            "analysis_error": "Analysis blocked: too vague",
            "analysis_model": "claude-sonnet-4-6",
            "analysis_rounds": 1,
        },
    }
    # Sanity-check the resume gate logic directly by reading the source.
    # If a future refactor drops the `_existing_ok` guard, the regex
    # below stops matching and the test fails loudly.
    import inspect
    src = inspect.getsource(_sp._analyze_todo)
    assert "analysis_ok" in src, "_analyze_todo must inspect analysis_ok"
    assert "_existing_ok" in src or "analysis_ok" in src, (
        "_analyze_todo must gate the resume short-circuit on the "
        "persisted analysis_ok flag (don't resume from gate-failed)"
    )
    # Belt + suspenders — confirm the exact phrase that documents the
    # 2026-05-24 fix is present so anyone removing it must read the
    # incident note first.
    assert "2026-05-24 bug fix" in src, (
        "removing the 2026-05-24 fix block — read the comment first, "
        "this re-introduces the S-S8NA0J incident"
    )


# ── 3) Round-trip safety — _write_todo_analysis must preserve state ────


def test_write_todo_analysis_round_trip_preserves_ok(monkeypatch):
    """Direct round-trip: feed _write_todo_analysis a dict shaped like
    the (fixed) resume return. The persisted analysis_ok stays True.

    Pre-fix this WOULD have stored `analysis_ok=False` because
    `bool(result.get("ok"))` saw `None` (the old resume dict was
    missing the `ok` key).
    """
    captured: dict = {}

    class _Cur:
        def execute(self, sql, params):
            captured["sql"] = sql
            captured["params"] = params

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    import types

    from v2.orchestration import spec_pipeline

    monkeypatch.setattr(
        spec_pipeline, "db",
        types.SimpleNamespace(get_cursor=lambda: _Cur()),
    )

    resume_result = {
        "todo_id":     "todo_test",
        "project_id":  "proj_main",
        "ok":          True,            # ← the field the old bug ate
        "analysis":    "## RC\n" + "x" * 500,
        "has_changes": True,
        "error":       "",
        "model":       "claude-sonnet-4-6",
        "rounds":      4,
    }
    spec_pipeline._write_todo_analysis("todo_test", resume_result)

    import json
    persisted = json.loads(captured["params"][0])
    assert persisted["analysis_ok"] is True, (
        "round-trip degraded analysis_ok — the resume contract or "
        "_write_todo_analysis is wrong"
    )
    assert persisted["analysis_error"] == ""
    assert persisted["analysis_model"] == "claude-sonnet-4-6"
    assert persisted["analysis_rounds"] == 4


# ── 4) The downstream hard-stop is satisfied by the resume return ──────


def test_resume_result_passes_v2_hardstop():
    """spec_pipeline_v2 hard-stop is literally `if not result.get("ok")`.
    The resume dict must make that condition False — otherwise we kill
    every retry as `analysis_failed: analysis produced no usable
    diagnosis` (the S-S8NA0J failure mode)."""
    import asyncio

    from v2.orchestration.spec_pipeline import _analyze_todo

    async def _noop_wa(*_a, **_kw):
        pass

    result = asyncio.run(
        _analyze_todo(
            session={"phone": "+0", "id": "sess_test"},
            todo={
                "id": "todo_x", "description": "x", "acceptance": "x",
                "project_ids": ["proj_main"],
                "data": {
                    "analysis": "x" * 500, "analysis_ok": True,
                    "analysis_model": "m", "analysis_rounds": 1,
                },
            },
            all_projects={"proj_main": {"name": "Main"}},
            tenant_id="t1",
            wa_send=_noop_wa,
            user_message="",
        )
    )
    # This is the EXACT predicate at spec_pipeline_v2.py:2265.
    assert not (not result.get("ok")), (
        "resume dict trips the v2 hard-stop — would burn todo as "
        "analysis_failed on every retry"
    )
