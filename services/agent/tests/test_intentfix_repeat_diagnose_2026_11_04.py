"""intentfix F6 (2026-11-04): repeated symptom reports are diagnosed even with
repeat-never-block on — silently (no card, no question) and FORCED after N consecutive
failed attempts on the same topic; the owner's runtime_diag toggle is respected; flag
repeat-diagnose off = the exact 11-03 never-block behaviour. Synthetic fixtures only.
"""
from __future__ import annotations

import asyncio

import pytest

from v2 import memory_wiring as mw
from v2 import prior_attempts as pa
from v2 import repeat_diagnose as rpd
from v2.runtime_diag import engine as rd_engine
from v2.runtime_diag import wiring as rdw


def _att(i, outcome, intent="theory"):
    return pa.Attempt(spec_id=f"spec_{i}", ref=f"S-TEST{i:02d}", state="completed_unverified",
                      created_at="2026-11-04T08:00:00+00:00", requester="u1", message="widget api returns nothing",
                      outcome=outcome, intent=f"{intent} {i}", blockers=["jev_false_completion"])


def _series(outcomes, symptoms=None):
    atts = [_att(i, o) for i, o in enumerate(outcomes, 1)]
    counted = [a for a in atts if a.outcome in ("verified", "unverified", "failed", "running")]
    return pa.RepeatResult(ordinal=len(counted) + 1, attempts=atts, counted=len(counted),
                           unverified=sum(a.outcome == "unverified" for a in atts),
                           failed=sum(a.outcome == "failed" for a in atts), symptoms=list(symptoms or []),
                           keywords=[], decision="card")


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for k in ("SQ_REPEAT_STOP_AFTER",):
        monkeypatch.delenv(k, raising=False)


# ── pure: decide ─────────────────────────────────────────────────────────
def test_consecutive_failed_counts_the_tail_only():
    assert rpd.consecutive_failed(_series(["unverified", "verified", "unverified", "failed"])) == 2
    assert rpd.consecutive_failed(_series(["unverified", "unverified", "verified"])) == 0
    assert rpd.consecutive_failed(_series(["failed", "unverified", "running", "not_counted"])) == 2
    assert rpd.consecutive_failed({"unverified": 3, "failed": 1}) == 4          # no per-attempt outcomes


def test_two_consecutive_failures_force_a_diagnosis():
    d = rpd.decide(_series(["verified", "unverified", "unverified"]), env_mode="on")
    assert d["run"] and d["forced"] and d["reason"] == "consecutive_failed:2" and d["mode"] == "on"


def test_long_unverified_series_replay_shape_dict_form():
    # the shape of a 6+ attempt same-topic series, as stored on the session (compact dict)
    s = _series(["unverified"] * 6).to_dict()
    d = rpd.decide(s, tenant_flag="", env_mode="on")
    assert d == {"run": True, "forced": True, "reason": "consecutive_failed:6", "consecutive": 6,
                 "after": 2, "mode": "on"}


def test_one_failure_with_symptom_runs_silently_unforced():
    d = rpd.decide(_series(["verified", "unverified"], symptoms=["لا يظهر"]), env_mode="shadow")
    assert d["run"] and not d["forced"] and d["reason"] == "symptoms"
    d2 = rpd.decide(_series(["verified", "unverified"]), env_mode="on")
    assert not d2["run"] and d2["reason"] == "no_trigger"


def test_owner_toggle_off_wins_and_env_off():
    s = _series(["unverified"] * 3)
    # the owner's toggle switches off the SANDBOX only; after N failures the static
    # diagnosis (config/code/logs before new code) is still forced
    d = rpd.decide(s, tenant_flag="off", env_mode="on")
    assert not d["run"] and d["forced"] and d["reason"] == "consecutive_failed:3;sandbox_owner_toggle_off"
    one = _series(["unverified"])
    assert rpd.decide(one, tenant_flag="off", env_mode="on")["reason"] == "owner_toggle_off"
    assert not rpd.decide(one, tenant_flag="off", env_mode="on")["forced"]
    assert rpd.decide(one, tenant_flag="on", env_mode="off")["reason"] == "env_off"
    assert rpd.decide(s, tenant_flag="on", env_mode="shadow")["mode"] == "on"


# ── run_silent ───────────────────────────────────────────────────────────
class _SM:
    def __init__(self):
        self.updates = []

    def reply_lang(self, *a, **k):
        return "en"

    def update(self, sid, data=None, **k):
        self.updates.append((sid, dict(data or {})))


class _Orch:
    def __init__(self):
        self.sent = []

    async def wa_send(self, phone, msg, channel, chat_id):
        self.sent.append(msg)

    def _get_user_projects(self, *a):
        return [{"id": "p"}]


def _silent(monkeypatch, r, *, tenant_flag=""):
    calls, ev = [], []

    async def _rfr(orch, **kw):
        await orch.wa_send("x", "🔬 progress", "slack", "C")       # must be muted
        calls.append(kw)
        return {"decision": "proceed_uncertain", "card": "CARD"}
    monkeypatch.setattr(rdw, "run_for_repeat", _rfr)
    monkeypatch.setattr(rd_engine, "tenant_flag", lambda t: tenant_flag)
    monkeypatch.setattr(mw._mh, "record", lambda *a, **k: ev.append(a[:2]))
    sm, orch = _SM(), _Orch()
    session = {"id": "s1", "data": {}}
    out = asyncio.run(rpd.run_silent(orch, sid="s1", session=session, text="widget api returns nothing", r=r,
                                     phone="u1", channel="slack", chat_id="C", tenant_id="t1", lang="en",
                                     session_manager=sm))
    return out, calls, orch, sm, session, ev


def test_run_silent_forced_marks_bug_scope_and_runs_diagnoser_muted(monkeypatch):
    r = _series(["unverified", "unverified", "failed"])
    out, calls, orch, sm, session, ev = _silent(monkeypatch, r)
    assert out["forced"] and out["runtime_diag"] == "proceed_uncertain"
    assert orch.sent == []                                          # no progress line, no card
    assert len(calls) == 1 and calls[0]["r"].force_repro is True and r.force_repro is False
    d = session["data"]
    assert d["discovery_scope_class"] == "bug" and d["discovery_scope_source"] == "repeat_diagnose"
    rec = d[rpd.SESSION_KEY]
    assert rec["forced"] and rec["consecutive"] == 3 and [a["ref"] for a in rec["attempts"]][-1] == "S-TEST03"
    assert ("repeat", "diagnose_decision") in ev and ("repeat", "diagnose_silent") in ev


def test_run_silent_owner_toggle_off_no_sandbox_but_static_diagnosis(monkeypatch):
    out, calls, orch, sm, session, _ev = _silent(monkeypatch, _series(["unverified"] * 4), tenant_flag="off")
    assert out["forced"] and not out["run"] and calls == []           # no sandbox reproduction
    assert session["data"].get("discovery_scope_class") == "bug"       # static diagnosis before code
    assert session["data"].get(rpd.SESSION_KEY)
    out1, calls1, _o, sm1, session1, _e = _silent(monkeypatch, _series(["unverified"]), tenant_flag="off")
    assert out1["reason"] == "owner_toggle_off" and calls1 == [] and sm1.updates == [] and session1["data"] == {}


def test_run_silent_never_raises(monkeypatch):
    async def _boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(rdw, "run_for_repeat", _boom)
    monkeypatch.setattr(rd_engine, "tenant_flag", lambda t: "")
    monkeypatch.setattr(mw._mh, "record", lambda *a, **k: None)
    out = asyncio.run(rpd.run_silent(_Orch(), sid="s", session={"data": {}}, text="t", r=_series(["failed"] * 2),
                                     phone="p", channel="c", chat_id="c", tenant_id="t", lang="en",
                                     session_manager=_SM()))
    assert out is None


# ── memory_wiring step (never-block branch) ──────────────────────────────
def _step(monkeypatch, r):
    calls = []
    monkeypatch.setattr(pa, "mode", lambda t="": "on")

    async def _run(**kw):
        return r, "", "PRIOR_ATTEMPTS block"
    monkeypatch.setattr(pa, "run", _run)
    monkeypatch.setattr(mw._mh, "record", lambda *a, **k: None)
    monkeypatch.setattr(mw, "_link_history", lambda *a, **k: None)
    monkeypatch.setattr(rd_engine, "tenant_flag", lambda t: "")

    async def _rfr(orch, **kw):
        calls.append(kw)
        await orch.wa_send("x", "🔬", "slack", "C")
        return {"decision": "proceed", "card": "CARD"}
    monkeypatch.setattr(rdw, "run_for_repeat", _rfr)
    sm, orch = _SM(), _Orch()
    session = {"id": "s1", "data": {}}
    out = asyncio.run(mw.run_prior_attempts_step(orch, sid="s1", session=session, text="widget api returns nothing",
                                                 phone="u1", channel="slack", chat_id="C", tenant_id="t1",
                                                 workspace_id="w", session_manager=sm))
    return out, calls, orch, session


def test_step_never_block_now_diagnoses_silently(monkeypatch):
    out, calls, orch, session = _step(monkeypatch, _series(["unverified", "unverified"]))
    assert out is None and orch.sent == [] and len(calls) == 1
    assert session["data"][rpd.SESSION_KEY]["forced"] is True


def test_prompt_block_empty_without_forced_record():
    assert rpd.prompt_block({}) == "" and rpd.prompt_block(None) == ""
    assert rpd.prompt_block({rpd.SESSION_KEY: {"forced": False}}) == ""
    blk = rpd.prompt_block({rpd.SESSION_KEY: {"forced": True, "consecutive": 3, "attempts": []}})
    assert "none conclusive" in blk
