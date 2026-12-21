"""Runtime diagnoser tenant OFF (Example, 2026-11-03): the owner set runtime_diag=off for his
tenant, but engine.mode only honoured a tenant ON — in prod every
repeat request still got «🔬 قبل أي تعديل جديد… sandbox…». Fix: an EXPLICIT tenant value wins
over the env in both directions. Diag off → run_for_repeat returns None (no 🔬, no sandbox) and
the repeat flow is the pre-Phase-9 one; memory (prior_attempts) stays ON and keeps recording;
the series_already_answered guard still prevents a second stop+ask.
"""
from __future__ import annotations

import asyncio

import pytest

import flags
from tests import test_repro_loop_2026_11_03 as rl
from v2 import memory_wiring as mw
from v2 import prior_attempts as pa
from v2.runtime_diag import engine, wiring


@pytest.fixture(autouse=True)
def _legacy_repeat_flow(monkeypatch):
    """These tests pin the pre-2026-11-03 repeat flow (card / stop+ask / diagnoser) = the
    repeat-never-block off rollback path; the default is tested in test_repeat_never_block."""


T1, TEN, _progress, _r = rl.T1, rl.TEN, rl._progress, rl._r
env = rl.env   # the repro-loop fixture (events / session manager / orch / fake diagnoser)
_REAL_MODE = engine.mode
EM = "tenant_b83fc28346c2f74d"


def _flags(monkeypatch, values: dict):
    def _get(key, *, tenant_id=None, user_id=None, default=None, parse_json=False):
        return values.get((key, tenant_id), default)
    monkeypatch.setattr(flags, "get", _get)


def test_mode_flag_read_failure_falls_back_to_env(monkeypatch):

    def _boom(*a, **k):
        raise RuntimeError("db down")
    monkeypatch.setattr(flags, "get", _boom)
    assert _REAL_MODE(EM) == "on"


def _real_mode(env, monkeypatch, flag):
    monkeypatch.setattr(engine, "mode", _REAL_MODE)
    _flags(monkeypatch, {} if flag is None else {("runtime_diag", TEN): flag})
    checked = []

    async def _checkout(tenant_id, projects, run_dir, prefer=None):
        checked.append(tenant_id)
        return {"Panel": "/nonexistent"}
    monkeypatch.setattr(wiring, "_checkout", _checkout)
    return checked


def _rfr(env, sid="s1", text=T1):
    s = {"id": sid, "data": {}}
    env.sm.sessions[sid] = s
    return asyncio.run(wiring.run_for_repeat(env.orch, sid=sid, session=s, text=text, r=_r(), phone="p",
                                             channel="slack", chat_id="D1", tenant_id=TEN, lang="ar",
                                             session_manager=env.sm))


def test_tenant_off_env_on_no_message_no_sandbox(env, monkeypatch):
    checked = _real_mode(env, monkeypatch, "off")
    assert _rfr(env) is None
    assert env.orch.sent == []                      # no 🔬 line
    assert env.diag.calls == [] and checked == []   # no sandbox, no clone
    assert not wiring._BG                           # no background (shadow) run either


def test_tenant_unset_env_on_unchanged(env, monkeypatch):
    checked = _real_mode(env, monkeypatch, None)
    out = _rfr(env)
    assert out and out.get("decision") == "ask"
    assert len(_progress(env.orch.sent)) == 1
    assert len(env.diag.calls) == 1 and checked == [TEN]
