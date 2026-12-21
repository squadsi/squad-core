"""Tests for the /analyze + /build feature (2026-06-14).

Covers:
  * dispatcher free-text (rest-of-line) param binding + backward-compat
  * analysis_store ref-code format + create/get round-trip (db mocked)
  * /analyze + /build gating by analyze-cmd-enabled
  * the /build reuse seam (handle_build_from_analysis seeds discovery and
    _handle_new_message skips re-discovery — source-pinned)
"""
from __future__ import annotations

import inspect

import pytest

# ── Dispatcher free-text ──────────────────────────────────────────────

def test_freetext_param_absorbs_rest_of_line():
    from commands.dispatcher import _bind_args
    from commands.parser import parse
    from commands.registry import lookup, register_handler

    @register_handler(name="zz_ft", description="x", freetext=True)
    async def _h(ctx, text: str = ""):
        pass

    spec = lookup("zz_ft")
    assert spec.freetext_param == "text"
    assert _bind_args(spec, parse("/zz_ft fix the login bug")) == {
        "text": "fix the login bug"
    }
    assert _bind_args(spec, parse("/zz_ft")) == {}  # empty → param omitted (optional)


def test_freetext_with_leading_positional():
    from commands.dispatcher import _bind_args
    from commands.parser import parse
    from commands.registry import lookup, register_handler

    @register_handler(name="zz_ft2", description="x", freetext=True)
    async def _h(ctx, mode: str = "", text: str = ""):
        pass

    spec = lookup("zz_ft2")
    assert spec.freetext_param == "text"
    # first token → mode, the rest joined → text
    assert _bind_args(spec, parse("/zz_ft2 fast fix the bug now")) == {
        "mode": "fast", "text": "fix the bug now"
    }


def test_nonfreetext_still_rejects_extra_args():
    from commands.dispatcher import BadArguments, _bind_args
    from commands.parser import parse
    from commands.registry import lookup, register_handler

    @register_handler(name="zz_one", description="x")
    async def _h(ctx, ref: str = ""):
        pass

    spec = lookup("zz_one")
    assert spec.freetext_param is None
    assert _bind_args(spec, parse("/zz_one S-ABC")) == {"ref": "S-ABC"}
    with pytest.raises(BadArguments):
        _bind_args(spec, parse("/zz_one a b c"))


def test_freetext_requires_a_param():
    from commands.registry import register_handler
    with pytest.raises(TypeError):
        @register_handler(name="zz_bad", description="x", freetext=True)
        async def _h(ctx):  # no param to absorb text
            pass


# ── analysis_store ────────────────────────────────────────────────────

def test_analysis_ref_format(monkeypatch):
    import db
    from v2 import analysis_store
    monkeypatch.setattr(db, "fetch_one", lambda *a, **k: None)  # no collision
    ref = analysis_store.generate_analysis_ref()
    import re
    assert re.match(r"^AN-[0-9A-HJKMNP-TV-Z]{6}$", ref), ref


def test_create_and_serialize_report(monkeypatch):
    """create_analysis serializes a DiscoveryReport and INSERTs it."""
    import db
    from v2 import analysis_store
    from v2.agents.discovery.models import DiscoveryReport, ProjectInvolvement

    captured = {}

    class _Cur:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql, vals): captured["sql"] = sql; captured["vals"] = vals
        def fetchone(self):
            # echo a row dict back
            return {"id": "an_x", "ref_code": "AN-ABCDEF",
                    "discovery_summary": "s", "tenant_id": "t1"}

    monkeypatch.setattr(db, "fetch_one", lambda *a, **k: None)  # ref: no collision
    monkeypatch.setattr(db, "get_cursor", lambda: _Cur())

    rep = DiscoveryReport(summary="found the thing", confidence=0.82)
    rep.per_project_analysis = [ProjectInvolvement(project_id="proj_a", affects=True)]
    row = analysis_store.create_analysis(
        tenant_id="t1", phone="p", user_message="why slow?", report=rep,
    )
    assert row and row["ref_code"] == "AN-ABCDEF"
    # INSERT carried the serialized report + denormalized fields
    assert "INSERT INTO analyses" in captured["sql"]
    # vals includes the Json(report) — find the summary + confidence
    assert "found the thing" in [v for v in captured["vals"] if isinstance(v, str)]
    assert 0.82 in [v for v in captured["vals"] if isinstance(v, float)]


def test_get_by_ref_is_tenant_scoped(monkeypatch):
    import db
    from v2 import analysis_store
    seen = {}

    def _fake(sql, params):
        seen["sql"] = sql; seen["params"] = params
        return {"ref_code": "AN-ABCDEF", "tenant_id": "t1"}

    monkeypatch.setattr(db, "fetch_one", _fake)
    analysis_store.get_analysis_by_ref("an-abcdef", "t1")
    # uppercased + tenant in the WHERE
    assert seen["params"] == ("AN-ABCDEF", "t1")
    assert "tenant_id = %s" in seen["sql"]


def test_analyze_usage_when_empty(monkeypatch):
    import asyncio

    from commands.context import CommandContext
    from commands.handlers import analysis as A
    ctx = CommandContext(tenant_id="t1", channel="whatsapp",
                         channel_user_id="p", channel_chat_id="c")
    res = asyncio.run(A.cmd_analyze(ctx, text="  "))
    assert "Usage" in res.text or "/analyze" in res.text


# ── /build reuse seam (source-pin, import-cache-safe) ─────────────────

def test_build_seam_present_in_orchestrator():
    from v2.orchestration import spec_orchestrator
    src = inspect.getsource(spec_orchestrator)
    # the public wrapper exists
    assert "async def handle_build_from_analysis" in src
    # _handle_new_message takes the prefetched_discovery param + seeds it
    assert "prefetched_discovery" in src
    assert 'data["discovery_prefetched"] = True' in src or \
           '_seed["discovery_prefetched"] = True' in src
    # discovery phase is skipped when prefetched
    assert "and not prefetched_discovery" in src


def test_build_handler_routes_through_pipeline():
    """The /build handler must call handle_build_from_analysis (the real
    pipeline), NOT generate_spec standalone — else no PR opens."""
    from commands.handlers import analysis as A
    src = inspect.getsource(A)
    assert "handle_build_from_analysis" in src
    assert "generate_spec" not in src  # must not bypass the pipeline


# ── _resolve_phone: Slack user → SquadCode phone (2026-06-14 fix) ──────

def test_resolve_phone_passthrough_for_whatsapp():
    from commands.context import CommandContext
    from commands.handlers import analysis as A
    ctx = CommandContext(tenant_id="t1", channel="whatsapp",
                         channel_user_id="+15551234567", channel_chat_id="c")
    assert A._resolve_phone(ctx) == "+15551234567"






# ── 3-second ack: slow work must NOT run before the handler returns ────
# Root cause of Slack "app did not respond": cmd_analyze did Slack-API
# identity resolution + a project DB lookup BEFORE returning the ack,
# blowing Slack's 3s slash-command budget (while /sq-help, which returns
# instantly, worked). These pin that resolution/projects are deferred.

def test_analyze_acks_without_running_slow_work(monkeypatch):
    import asyncio

    from commands.context import CommandContext
    from commands.handlers import analysis as A
    called = {"resolve": 0, "projects": 0}
    # if EITHER of these runs before the ack returns, the test fails the
    # latency contract — make them blow up so a pre-ack call is obvious
    monkeypatch.setattr(A, "_resolve_phone",
                        lambda ctx: called.__setitem__("resolve", called["resolve"] + 1) or "p")
    monkeypatch.setattr(A, "_proj_list_for",
                        lambda phone, tid: called.__setitem__("projects", called["projects"] + 1) or [])
    # stop the background task from actually doing anything
    monkeypatch.setattr(asyncio, "create_task", lambda coro: coro.close() or None)

    ctx = CommandContext(tenant_id="t1", channel="slack",
                         channel_user_id="U1", channel_chat_id="C1",
                         meta={"slack_team_id": "T1"})
    res = asyncio.run(A.cmd_analyze(ctx, text="why slow?"))
    # the ack returned immediately…
    assert res.status == "ok" and ("Looking into it" in res.text or res.text)
    # …and neither slow call ran on the ack path (they live in _run now)
    assert called["resolve"] == 0
    assert called["projects"] == 0


def test_build_acks_without_db_lookup_pre_return(monkeypatch):
    import asyncio

    from commands.context import CommandContext
    from commands.handlers import analysis as A
    hits = {"db": 0}
    import v2.analysis_store as store
    monkeypatch.setattr(store, "get_analysis_by_ref",
                        lambda ref, tid: hits.__setitem__("db", hits["db"] + 1) or None)
    monkeypatch.setattr(asyncio, "create_task", lambda coro: coro.close() or None)

    ctx = CommandContext(tenant_id="t1", channel="slack",
                         channel_user_id="U1", channel_chat_id="C1",
                         meta={"slack_team_id": "T1"})
    res = asyncio.run(A.cmd_build(ctx, ref="AN-ABC123"))
    assert res.status == "ok"
    # DB lookup deferred into the background task — not on the ack path
    assert hits["db"] == 0


def test_detect_lang_uses_80pct_proportion_rule():
    # /ask + /analyze reply language now follows the same >=80% rule as /feature.
    from commands.handlers.analysis import _detect_lang
    assert _detect_lang("Investigate the lesson summary endpoint") == "en"
    assert _detect_lang("حقّق بإندبوينت ملخّص الدرس وين موجود") == "ar"
    # mostly-English with a stray Arabic word stays English (old detector flipped)
    assert _detect_lang("Investigate the CoachAI ملخّص endpoint flow now") == "en"
    # no letters → inconclusive so _reply_lang can fall back to profile language
    assert _detect_lang("?? 100% 🎯") == ""
