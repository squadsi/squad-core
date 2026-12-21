"""tests/test_planner_clip_telemetry_2026_11_07.py — planner context clip telemetry (telemetry ONLY).

clipfix 2026-11-07 (Alex approved telemetry-only): _plan_milestone logs ONE 'planner_context_clip' line per
planning run saying what survives unified.py's SQ_PLAN_CONTEXT_CHARS head clip. It must never change the planner
context and never raise. Synthetic data only (made-up docs / request / memory blocks).
"""
from __future__ import annotations

import copy
import inspect

import pytest

from observability.log_privacy import is_content_key
from v2.orchestration import planner_clip_telemetry as pct
from v2.orchestration import spec_pipeline as sp

DOCS = "# CLAUDE.md\n" + ("conventions line\n" * 1250)          # ~21k chars of vibe docs
PARTS = ["## ALREADY BUILT (reuse)\nreuse the existing CouponService", "## ATLAS indexed symbols\n" + "sym\n" * 500]
REQ = "add coupon codes to checkout"


def _build(monkeypatch, *, docs=DOCS, parts=PARTS, lang="ar"):
    monkeypatch.setattr(sp, "_load_project_vibe_context", lambda *a, **k: docs)
    return sp._build_analyzer_context(
        user_message=REQ, primary_project={"name": "demo"}, tenant_id="t-demo",
        extra="\n\n".join(parts), user_language=lang, require_acceptance_check=False)


def test_plan_milestone_call_site_is_fire_and_forget():
    src = inspect.getsource(sp._plan_milestone)
    lines = [ln for ln in src.splitlines() if "_pct.emit(" in ln]
    assert len(lines) == 1, "exactly one telemetry call per planning run"
    ln = lines[0]
    assert "= _pct.emit(" not in ln and "planner_context =" not in ln  # result never fed back
    # after the corrective prepend, before the planner call
    assert src.index("_ppc.compose(") < src.index("_pct.emit(") < src.index(
        "context=planner_context")


def test_measures_the_clip(monkeypatch):
    monkeypatch.delenv("SQ_PLAN_CONTEXT_CHARS", raising=False)
    ctx = _build(monkeypatch)
    rec = pct.emit(ctx, extra_parts=PARTS, user_message=REQ, milestone={"id": "ms_demo_2"},
                   session={"tenant_id": "t-demo"}, todo={"id": "todo_1"}, prior_fail=True)
    assert rec["cap"] == 16000 and rec["clipped"] is True and rec["context_chars"] == len(ctx)
    assert rec["docs_prefix_chars"] == ctx.index("## Original user request") >= len(DOCS)
    assert rec["request_frac"] == 0.0 and rec["mem_frac"] == 0.0 and rec["language_frac"] == 0.0
    assert rec["mem_blocks_total"] == 2 and rec["mem_blocks_lost"] == 2 and rec["mem_blocks_kept"] == 0
    assert rec["mem_lost_tags"] == ["ALREADY BUILT reuse", "ATLAS indexed symbols"]
    assert (rec["milestone_id"], rec["tenant_id"], rec["todo_id"], rec["prior_fail"]) == (
        "ms_demo_2", "t-demo", "todo_1", True)


def test_small_docs_everything_survives(monkeypatch):
    ctx = _build(monkeypatch, docs="# CLAUDE.md\nshort", lang="en")
    rec = pct.measure(ctx, extra_parts=PARTS, user_message=REQ)
    assert rec["clipped"] is False and rec["request_frac"] == 1.0 and rec["mem_frac"] == 1.0
    assert rec["mem_blocks_kept"] == 2 and rec["mem_lost_tags"] == [] and rec["language_frac"] == -1.0


def test_partial_memory_and_cap_env(monkeypatch):
    ctx = _build(monkeypatch)
    start = ctx.index("## ATLAS")
    monkeypatch.setenv("SQ_PLAN_CONTEXT_CHARS", str(start + 100))
    rec = pct.measure(ctx, extra_parts=PARTS, user_message=REQ)
    assert rec["cap"] == start + 100 and rec["request_frac"] == 1.0
    assert rec["mem_blocks_kept"] == 1 and rec["mem_blocks_partial"] == 1 and 0 < rec["mem_frac"] < 1
    monkeypatch.setenv("SQ_PLAN_CONTEXT_CHARS", "junk")
    assert pct.context_cap() == 16000


def test_cap_mirrors_unified():
    from v2.agents import unified
    src = inspect.getsource(unified.run_unified_analysis)
    assert 'int(os.getenv("SQ_PLAN_CONTEXT_CHARS", "16000") or "16000")' in src
    assert ".project_context(context, _ctx_cap)" in src     # 2026-11-09: clip moved to planner_protected
    from v2.orchestration import planner_protected as _ppc
    assert "ctx[:cap]" in inspect.getsource(_ppc.project_context)


def test_no_content_in_the_log_line(monkeypatch):
    ctx = _build(monkeypatch)
    rec = pct.measure(ctx, extra_parts=PARTS, user_message=REQ)
    assert not [k for k in rec if is_content_key(k)]
    flat = repr(rec)
    assert REQ not in flat and "CouponService" not in flat and "conventions" not in flat
    assert pct._tag("## Prior attempt on src/app/x.ts — «ممنوع» (secret=abc)") == "Prior attempt on src/app/x ts secret abc"


@pytest.mark.parametrize("boom", ["measure", "log"])
def test_exceptions_are_swallowed(monkeypatch, boom):
    if boom == "measure":
        monkeypatch.setattr(pct, "measure", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    else:
        class _L:
            def info(self, *a, **k):
                raise RuntimeError("log down")

            def debug(self, *a, **k):
                raise RuntimeError("log down too")
        monkeypatch.setattr(pct, "_log", _L())
    assert pct.emit("ctx", extra_parts=["## A\nb"], user_message="r", milestone={"id": "m"}) == {}


def test_garbage_inputs_never_raise():
    class _BadGet:
        def get(self, k):
            raise KeyError(k)
    for ctx in (None, 123, b"bytes", "", "x" * 50):
        pct.emit(ctx, extra_parts=[None, 5, "", "## H\nz"], user_message=None,
                 milestone=_BadGet(), session=object(), todo="todo")
    assert pct.emit("abc", extra_parts=None, milestone=_BadGet())["milestone_id"] == ""


def test_overhead_is_negligible(monkeypatch):
    ctx = _build(monkeypatch)
    rec = pct.emit(ctx, extra_parts=PARTS * 8, user_message=REQ)
    assert rec["elapsed_us"] < 20000
