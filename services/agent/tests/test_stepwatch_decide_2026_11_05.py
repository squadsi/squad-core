"""2026-11-05 (Alex, ini_ecbe33aaaa es162): a project step parked on a planner question;
plain_question.rewrite said Squad settles it itself ({decide, snap}) but step_watch read
pq["en"] -> KeyError 'en' on every tick (step_watch_planner_failed): no card, no decision,
no resume. Now step_watch decides (once), resumes the SAME session with a grounding note,
tells the owner in ONE plain line; an empty decide -> the card; any odd rewrite() shape ->
the raw texts, never a crash. Synthetic data only (made-up repos / questions)."""
from __future__ import annotations

import asyncio
import os

import pytest

from initiatives import assumption_check as acm
from initiatives import owner_clarity as oc
from initiatives import plain_question as pq
from initiatives import step_watch as sw

T = "tenant_synth"
INI = {"id": "ini_synth", "name": "Bakery Orders"}
ES = {"id": 901, "epic_id": 77, "title": "Add the order export script", "status": "dispatched",
      "spec_id": "spec_synth", "initiative_id": "ini_synth", "phase_id": 5}
Q = ("There is no export manifest in the repo and the current code saves each order line "
     "with only its type, no id per line. Should I add an id field per line or keep the list "
     "as it is?")
DEC = {"ar": "رح خلّي كل طلب إله رقم خاص فيه حتى نقدر نرجّع التصدير بأمان.",
       "en": "I'll give each order its own number so an export can be undone safely.",
       "answer": "Add a stable id per order line in the export manifest; keep the saved list "
                 "shape unchanged."}
DECIDE = {"decide": DEC, "snap": {pq.SNAP_KEY: {"v": 1, "source": "step_question"}}}
CARD = {"en": "PLAIN EN CARD", "ar": "بطاقة عربية", "snap": {pq.SNAP_KEY: {"v": 1}}}


def _run(c):
    return asyncio.run(c)


def _sess(asked_at="2026-11-05T08:07:38+00:00", ms="ms_synth2"):
    return {"id": "sess-synth", "phone": "epic:77:901", "chat_id": "epic:77:901",
            "state": "spec_awaiting_planner_answer", "tenant_id": T,
            "data": {"pending_planner_question": {
                "question": Q, "todo_idx": 1, "milestone_id": ms, "asked_at": asked_at,
                "project_id": "proj_shop", "project_name": "Shop Web", "spec_id": "spec_synth"},
                "todo_pipeline_v2": {"todo_idx": 1, "completed_todos": [
                    {"idx": 0, "ok": True, "milestones": [
                        {"ok": True, "project_id": "proj_shop", "files_changed": ["a/x.js"],
                         "branch": "squadcode/synth"}]}]}}}


@pytest.fixture
def ev(monkeypatch):
    rows: list = []
    monkeypatch.setattr(sw, "_rows", lambda epic_id: [dict(r) for r in rows])
    monkeypatch.setattr(sw, "_record", lambda epic_id, key, **d: rows.append({"key": key, **d}))
    ops: list = []
    monkeypatch.setattr(sw, "ops_attention", lambda t, **k: ops.append(k))
    sent: list = []

    async def _notice(t, ini, en, ar):
        sent.append({"en": en, "ar": ar})
        return 1
    monkeypatch.setattr(sw, "notice", _notice)
    resumed: list = []
    st = {"reply": "✅ Got it — re-planning", "raise": None}

    async def _resume(sess, text, orch):
        if st["raise"]:
            raise st["raise"]
        resumed.append(text)
        return st["reply"]
    monkeypatch.setattr(sw, "_resume_with", _resume)

    async def _xr(*a, **k):
        return {}
    monkeypatch.setattr(sw, "_cross_repo", _xr)
    import initiatives.approvals as ap
    asked: list = []

    async def _ask(**k):
        asked.append(k)
        return 9001
    monkeypatch.setattr(ap, "ask_open_question", _ask)
    rw = {"out": DECIDE, "calls": 0}

    async def _rewrite(*a, **k):
        rw["calls"] += 1
        return rw["out"]
    monkeypatch.setattr(pq, "rewrite", _rewrite)
    monkeypatch.setattr(oc, "phrase", lambda *a, **k: {})   # no LLM in tests
    monkeypatch.setattr(sw, "decide_enabled",
                        lambda tenant_id="": os.getenv(sw.DECIDE_FLAG, "on") != "off")
    return {"rows": rows, "ops": ops, "sent": sent, "resumed": resumed, "asked": asked,
            "rw": rw, "st": st}


# ── shared helpers (every rewrite() caller) ─────────────────────────────

def test_decision_reads_only_a_usable_decide():
    assert pq.decision(DECIDE) == DEC
    assert pq.decision({"decide": {}, "snap": {}}) == {}
    assert pq.decision(CARD) == {} and pq.decision({}) == {} and pq.decision(None) == {}
    assert pq.decision({"decide": "yes"}) == {}
    assert pq.is_decide({"decide": {}, "snap": {}}) and not pq.is_decide(CARD)


@pytest.mark.parametrize("res", [DECIDE, {"decide": {}, "snap": {}}, {}, None, {"en": "only en"},
                                 {"ar": "فقط"}, {"en": "x", "ar": ""}, {"snap": {}}, "junk",
                                 {"en": "x", "ar": "y", "snap": "bad"}])
def test_card_never_raises_and_falls_back_to_the_raw_texts(res):
    c = pq.card(res, "RAW EN", "RAW AR")
    if isinstance(res, dict) and res.get("en") == "x" and res.get("ar") == "y":
        assert (c["en"], c["ar"], c["snap"]) == ("x", "y", {})
    else:
        assert (c["en"], c["ar"], c["snap"], c["plain"]) == ("RAW EN", "RAW AR", {}, False)


def test_card_uses_a_whole_rewritten_card():
    c = pq.card({**CARD, "headline": {"en": "❓ q", "ar": "❓ س"}}, "RAW EN", "RAW AR")
    assert (c["en"], c["ar"], c["plain"]) == ("PLAIN EN CARD", "بطاقة عربية", True)
    assert c["snap"] == CARD["snap"] and c["headline"]["ar"] == "❓ س"


# ── assumption_check reads rewrite() through the same helper ────────────

def test_assumption_card_with_a_partial_rewrite_does_not_crash(monkeypatch):
    import initiatives.approvals as ap
    import initiatives.architecture as arch
    asked: list = []

    async def _ask(**k):
        asked.append(k)
        return 4242

    async def _rewrite(*a, **k):
        return {"en": "half a card"}               # no 'ar', no 'snap'
    monkeypatch.setattr(ap, "ask_open_question", _ask)
    monkeypatch.setattr(pq, "rewrite", _rewrite)
    monkeypatch.setattr(arch, "project_lang", lambda ini: "ar")
    monkeypatch.setattr(acm, "_set", lambda *a, **k: None)
    monkeypatch.setattr(acm, "classify", lambda title: {"kind": "ask"})
    monkeypatch.setattr(oc, "topic_kind", lambda *a, **k: oc.BUSINESS)
    rows = [{"id": 31, "title": "Orders over the daily cap wait for the manager",
             "raci_snapshot": {"acheck": {}}}]
    out = _run(acm._precheck_rows(T, INI, ES, rows, ask=True, clarity=True, settled=[]))
    assert out == {"hold": True, "assumption": 31, "asked": 4242}
    assert asked[0]["question"] != "half a card" and asked[0]["question_ar"]
