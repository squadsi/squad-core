"""test_kickoff_arch_order — owner bugs 2026-10-26 23:32 UTC (Acme Funnels).

1. ORDER: the integration architecture card arrived at ▶ Plan after the tracker
   showed ✓ Decisions ✓ Questions. Architecture (language, database, where the
   module lives / integration) is BLOCKING: asked at kickoff — when the sheet is
   approved, before the inventory checks and before any plan draft (the plan
   job waits). The tracker never shows ✓ for a stage with an open blocking
   decision; a still-running inventory is ⏳, never ✓.
2. CARD: every repo in scope with its stack (unindexed → "stack unknown", a
   NestJS skeleton read from its manifest), the owner's own words, ⚠️ on a
   conflict with them + a recommendation that follows the owner; the user's
   language; buttons ✅ موافق / ✏️ غيّر / ❓ سؤال — never "Reply 'ok'".
3. ACK: every press acks fast and changes the card IN PLACE — who · what ·
   channel · time, buttons gone (↩️ Cancel while text is awaited); a double
   press is idempotent; Telegram answers the callback within ACK_WITHIN_S.

EN + AR, Slack + Telegram. Synthetic fixtures only (no customer content).
"""
from __future__ import annotations

import asyncio
import pathlib

import pytest

from addons.slack import render as render_slack
from chat import actions, cards, repo
from initiatives import arch_card as ac
from initiatives import architecture as arch
from initiatives import guide, stacks
from tests.test_chat_ux_p1 import T, _card, _click, _run, _updates, _wa_user, cards_on, env  # noqa: F401 — fixtures

_AGENT = pathlib.Path(__file__).resolve().parents[1]

# synthetic repos shaped like the live case (names only — no customer code)
V1 = {"name": "Acme Backend V1", "language": "C# .NET", "framework": "ASP.NET Core",
      "database": "SQL Server", "label": "Acme Backend V1: C# .NET (ASP.NET Core) on SQL Server",
      "files": 2400, "known": True, "role": "target"}
AIP = {"name": "Acme AI Project", "language": "C# .NET", "framework": "", "database": "",
       "label": "Acme AI Project: C# .NET", "files": 300, "known": True, "role": "target"}
APP = {"name": "Acme Main App", "language": "TypeScript", "framework": "Angular",
       "database": "", "label": "Acme Main App: TypeScript (Angular)", "files": 2200,
       "known": True, "role": "target"}
FB_NEST = {"name": "FunnelsBack", "language": "TypeScript", "framework": "NestJS",
           "database": "PostgreSQL", "label": "FunnelsBack: TypeScript (NestJS) on PostgreSQL",
           "files": 1, "known": True, "role": "target"}
FB_UNKNOWN = {**stacks.unknown("FunnelsBack", files=1), "role": "target"}
FF_UNKNOWN = {**stacks.unknown("Funnels Front", files=1), "role": "target"}
OWNER = ["Use Backend V1 (C# / MSSQL) for the new APIs — no new stack."]
PROPOSAL = ("Standalone module. Funnels Front calls FunnelsBack; FunnelsBack calls AI "
            "Project for generation.")


# ── 2. card quality (PURE) ───────────────────────────────────────────────

def test_skeleton_repo_stack_is_read_from_its_manifest():
    s = stacks.summarize("FunnelsBack", exts={"json": 1}, paths=["nest-cli.json"])
    assert s["language"] == "TypeScript" and s["framework"] == "NestJS"
    assert s["known"] and s["files"] == 1
    empty = stacks.summarize("Funnels Front", exts={"md": 1})
    assert empty["language"] == "" and not empty["known"]


def test_every_linked_repo_is_listed_even_unindexed(monkeypatch):
    from initiatives import store
    monkeypatch.setattr(store, "tenant_repos", lambda t: [
        {"project_id": "p1", "name": "Acme Backend V1"}, {"project_id": "p2", "name": "FunnelsBack"},
        {"project_id": "p3", "name": "Funnels Front"}])
    monkeypatch.setattr(store, "initiative_repos", lambda t, i, role=None: [
        {"project_id": "p3", "role": "target"}, {"project_id": "p1", "role": "context"},
        {"project_id": "p2", "role": "target"}])
    found = {"p1": {**V1}, "p2": None, "p3": stacks.summarize("Funnels Front", exts={"md": 1})}
    monkeypatch.setattr(stacks, "detect_repo", lambda t, pid, name: found[pid])
    got = stacks.for_initiative(T, "ini_x")
    assert [g["name"] for g in got] == ["Funnels Front", "FunnelsBack", "Acme Backend V1"]
    assert [g["known"] for g in got] == [False, False, True]
    assert got[0]["role"] == "target" and got[2]["role"] == "context"
    assert "FunnelsBack: stack unknown" in stacks.line(got)


def test_conflict_flagged_when_proposal_relies_on_a_repo_against_the_owner():
    repos = [V1, AIP, APP, FB_NEST, FF_UNKNOWN]
    cf = ac.conflicts([PROPOSAL], OWNER, repos)
    assert cf and {c["axis"] for c in cf} == {"language", "database"}
    assert all(c["via"] == ["FunnelsBack"] for c in cf)
    assert ac.scope_conflicts(OWNER, repos)          # FunnelsBack is in scope
    # an Angular front + a C# API is normal — never a language conflict
    assert ac.conflicts(["Acme Main App (Angular) calls Backend V1"], OWNER, repos) == []


def test_unknown_stack_repo_relied_on_is_flagged():
    assert sorted(ac.unknown_relied([PROPOSAL], [V1, AIP, FB_UNKNOWN, FF_UNKNOWN])) == \
        ["Funnels Front", "FunnelsBack"]


@pytest.mark.parametrize("lang", ["en", "ar"])
def test_integration_card_lists_every_repo_flags_and_recommends(lang):
    repos = [V1, AIP, APP, FB_NEST, FF_UNKNOWN]
    item = {"cat": "integration", "texts": [PROPOSAL], "evidence": [], "idx": []}
    c = arch.build_card(item, repos=repos, owners=OWNER, lang=lang)
    # 2026-10-27 owner: the card is SHORT — every repo + stack lives behind 🔎
    text, det = c[f"text_{lang}"], c[f"details_{lang}"]
    for r in repos:
        assert r["name"] in det, r["name"]               # FunnelsBack + Funnels Front too
    assert "NestJS" in det and "PostgreSQL" in det
    assert text.count("⚠️") == 1 and "Reply" not in text and "'ok'" not in text
    assert "= " not in text                              # no legend explaining the buttons
    if lang == "ar":
        assert "تعارض" in det and "توصيتي" in text
        assert "قاعدة البيانات" in det and "التقنيات مش معروفة" in det
        assert c["recommended"].startswith("نمشي حسب كلامك")
    else:
        assert "Conflict" in det and "My recommendation" in text
        assert "stack unknown" in det and c["recommended"].startswith("follow what you said")
    assert "(not FunnelsBack)" in c["rec_en"] and "(مش FunnelsBack)" in c["rec_ar"]


def test_no_recommendation_means_no_ok_button():
    c = arch.build_card({"cat": "hosting", "texts": [], "forced": True}, repos=[], owners=[],
                        lang="ar")
    assert c["recommended"] == "" and "ما رح خمّن" in c["text_ar"]
    dec = {"source": "question:squad", "subject_kind": "architecture",
           "raci_snapshot": {"arch": {"recommended": ""}}}
    assert cards.decision_kind(dec) == "question"
    dec["raci_snapshot"]["arch"]["recommended"] = "C# .NET"
    assert cards.decision_kind(dec) == "arch"


def test_plan_recommendation_against_a_decided_topic_is_never_silent():
    plan = {"architecture": [{"topic": "language", "recommendation":
                              "FunnelsBack: NestJS API with PostgreSQL"}]}
    got = arch.contradictions(plan, decided={"language_framework"},
                              binding=["Language / framework: C# .NET on SQL Server"],
                              repos=[V1, FB_NEST])
    assert [g["cat"] for g in got] == ["language_framework"] and got[0]["contradicts"]
    ok = arch.contradictions({"architecture": [{"topic": "language", "recommendation":
                                                "C# .NET 8 Web API in Backend V1"}]},
                             decided={"language_framework"},
                             binding=["Language / framework: C# .NET on SQL Server"],
                             repos=[V1])
    assert ok == []




def test_answered_binds_the_recommendation(monkeypatch):
    rows = [{"id": 9, "status": "active", "subject_key": "kickoff:147:language_framework",
             "outcome": "answer: ok", "decided_at": None,
             "raci_snapshot": {"arch": {"cat": "language_framework", "texts": ["NestJS"],
                                        "recommended": "follow what you said — «C# / MSSQL»"},
                               "arch_accepted": True}}]
    monkeypatch.setattr(arch, "_rows", lambda t, i, s=None: rows)
    assert arch.answered(T, "ini_x")[0]["text"].endswith("«C# / MSSQL»")


# ── 1. order: kickoff first, the plan waits ──────────────────────────────

def _ini(status="inventory", kind="continuation", lang="ar"):
    return {"id": "ini_x", "tenant_id": T, "kind": kind, "status": status, "name": "Funnels",
            "charter_json": {"kickoff": {"lang": lang, "slots": {}},
                             "versions": [{"goal": "Funnels for courses",
                                           "constraints": list(OWNER), "decisions": []}]}}


def test_kickoff_asks_language_db_and_integration_in_the_users_language(monkeypatch):
    from initiatives import approvals, flag
    asked = []
    monkeypatch.setattr(flag, "is_active", lambda t: True)
    monkeypatch.setattr(arch, "_charter_decision_id", lambda t, i: 147)
    monkeypatch.setattr(arch, "kickoff_blockers", lambda t, i: [])
    monkeypatch.setattr(arch, "kickoff_done", lambda t, i, c: False)
    monkeypatch.setattr(arch, "decided_categories", lambda t, i, ini=None: set())
    monkeypatch.setattr(arch, "filter_items", lambda t, ini, items, **kw: items)
    monkeypatch.setattr(arch, "scope_repos", lambda t, i: [V1, AIP, APP, FB_NEST, FF_UNKNOWN])
    monkeypatch.setattr(arch, "_targets", lambda t, i: "")

    async def ask(**kw):
        asked.append(kw)
        return 100 + len(asked)
    monkeypatch.setattr(approvals, "ask_open_question", ask)
    ids = _run(arch.ask_for_kickoff(T, _ini()))
    assert ids == [101, 102, 103]
    keys = [k["subject_key"] for k in asked]
    assert keys == ["kickoff:147:language_framework", "kickoff:147:database",
                    "kickoff:147:integration"]
    for k in asked:
        assert k["lang"] == "ar" and k["subject_kind"] == "architecture"
        q = k["snapshot_extra"]["q"]
        assert q["v"] == 2 and "توصيتي" in k["question_ar"] and len(k["question_ar"]) < 600
        assert "FunnelsBack" in q["details_ar"] and "Funnels Front" in q["details_en"]
        assert "قبل ما جرد الكود" in q["details_ar"]
        snap = k["snapshot_extra"]["arch"]
        assert snap["stage"] == "kickoff" and snap["recommended"].startswith("نمشي حسب كلامك")
        assert "language" in snap["conflicts"]


def test_kickoff_round_is_idempotent(monkeypatch):
    from initiatives import flag
    monkeypatch.setattr(flag, "is_active", lambda t: True)
    monkeypatch.setattr(arch, "_charter_decision_id", lambda t, i: 147)
    monkeypatch.setattr(arch, "kickoff_blockers", lambda t, i: [{"id": 5}])
    assert _run(arch.ask_for_kickoff(T, _ini())) == []
    monkeypatch.setattr(arch, "kickoff_blockers", lambda t, i: [])
    monkeypatch.setattr(arch, "kickoff_done", lambda t, i, c: True)
    assert _run(arch.ask_for_kickoff(T, _ini())) == []


def test_plan_draft_waits_for_open_kickoff_architecture(monkeypatch):
    from initiatives import flag, gates, store
    from initiatives import plan as pl
    monkeypatch.setattr(flag, "is_active", lambda t: True)
    monkeypatch.setattr(store, "get", lambda t, i: _ini(status="planning"))
    seen = {}

    async def gate(t, ini, lang=""):
        seen["lang"] = lang
        return [101]
    monkeypatch.setattr(arch, "kickoff_gate", gate)
    monkeypatch.setattr(pl, "llm_json", lambda *a, **k: pytest.fail("no plan before arch"))
    out = _run(gates.draft_plan(T, "ini_x"))
    assert out["reason"] == "architecture_open" and out["architecture_questions"] == [101]
    assert seen["lang"] == "ar"          # the plan job's language = the project's


def test_charter_approval_asks_architecture_before_inventory():
    src = (_AGENT / "initiatives" / "store.py").read_text()
    body = src[src.index("def decide_charter("):src.index("def user_templates(")]
    assert body.index("architecture.schedule_kickoff") < body.index("inventory.schedule(")


def test_last_kickoff_answer_schedules_the_waiting_plan(monkeypatch):
    from initiatives import gates, notify, plan_store, store
    monkeypatch.setattr(store, "get", lambda t, i: _ini(status="planning"))
    monkeypatch.setattr(store, "get_user", lambda u, t: {"id": u, "name": "Alex"})
    monkeypatch.setattr(arch, "kickoff_blockers", lambda t, i: [])
    from initiatives import question_queue
    monkeypatch.setattr(question_queue, "open_rows", lambda t, i: [])
    monkeypatch.setattr(plan_store, "pending", lambda t, i, *a: None)
    sched, sent = [], []
    monkeypatch.setattr(gates, "schedule_plan", lambda t, i, **kw: sched.append(kw))

    async def send(t, u, en, ar, **kw):
        sent.append(ar)
    monkeypatch.setattr(notify, "send", send)
    _run(arch._follow_up(T, "ini_x", "kickoff:147:integration", "alex"))
    assert sched and sched[0]["key"] == "arch-kickoff:147"
    assert "عم جهّز الخطة" in sent[0]


@pytest.mark.parametrize("lang", ["en", "ar"])
def test_tracker_never_ticks_a_stage_with_open_architecture(lang):
    f = guide.Facts(status="planning", kind="continuation", arch_open=4,
                    gate={"decision_type": "plan_approval", "id": 158})
    line = guide.tracker_full(f, lang)
    lab = guide.LABELS["decisions"][1 if lang == "ar" else 0]
    assert f"▶ {lab} (4)" in line and f"✓ {lab}" not in line
    assert "✓ " + guide.LABELS["questions"][1 if lang == "ar" else 0] not in line
    step = guide.next_step(f, name="Funnels", lang=lang)
    assert step.key == "arch" and step.needs_you
    assert cards.localize_label(step.label, lang) == ("🏗️ احسم المعمارية" if lang == "ar"
                                                      else "🏗️ Decide the architecture")
    items = {i["key"]: i for i in guide.tracker_items(f, lang)}
    assert items["decisions"]["state"] == "current" and items["decisions"]["count"] == 4


def test_running_inventory_is_never_ticked():
    f = guide.Facts(status="inventory", kind="continuation", arch_open=3)
    line = guide.tracker_full(f, "en")
    assert "⏳ Inventory" in line and "✓ Inventory" not in line and "▶ Decisions (3)" in line
    assert guide.tracker_full(guide.Facts(status="inventory", kind="continuation"), "en") \
        .count("▶ Inventory") == 1


def test_new_build_shows_decisions_before_plan():
    f = guide.Facts(status="planning", kind="new", arch_open=2)
    assert guide.stages_for(f).index("decisions") < guide.stages_for(f).index("plan")
    assert guide.current_stage(f) == "decisions"
    assert "decisions" not in guide.stages_for(guide.Facts(status="planning", kind="new"))


def test_facts_reads_open_architecture(monkeypatch):
    from initiatives import gates, store
    monkeypatch.setattr(store, "resolve_cell", lambda *a: {"A": "alex"})
    monkeypatch.setattr(gates, "pending_gate", lambda t, i: None)
    monkeypatch.setattr(arch, "open_questions", lambda t, i, prefix="": [{"id": 1}, {"id": 2}])
    f = guide.facts(T, _ini(status="planning"))
    assert f.arch_open == 2 and guide.current_stage(f) == "decisions"


# ── 3. buttons: ack + update in place ────────────────────────────────────

def _arch_dec(w, did, rec="C# .NET on SQL Server"):
    d = w.dec(did, dtype="technical_approach", source="question:squad",
              subject_kind="architecture")
    d["raci_snapshot"]["arch"] = {"cat": "integration", "recommended": rec}
    return d


def _ctx_texts(blocks):
    return " | ".join(b["elements"][0]["text"] for b in blocks if b["type"] == "context")


def _btn_ids(blocks):
    return [e["action_id"] for b in blocks if b["type"] == "actions" for e in b["elements"]]


@pytest.mark.parametrize("lang,who_line,cancel", [
    ("en", "Alex is answering · Slack", "↩️ Cancel"),
    ("ar", "Alex عم يجاوب · Slack", "↩️ إلغاء")])
def test_answer_press_updates_the_card_in_place(env, cards_on, lang, who_line, cancel):  # noqa: F811
    fr, w = env
    w.dec(9, dtype="open_question", source="question:squad")
    aid = _card(fr, w, 9, "question", lang=lang)
    res = _click(aid, "answer")
    assert res.state == "pending_text"
    up = _updates(w)
    assert len(up) == 1 and up[0]["ts"] == "9.0"
    assert _btn_ids(up[0]["blocks"]) == ["sqa_cancel"]                 # Answer is gone
    labels = [e["text"]["text"] for b in up[0]["blocks"] if b["type"] == "actions"
              for e in b["elements"]]
    assert labels == [cancel]
    ctx = _ctx_texts(up[0]["blocks"])
    assert who_line in ctx and "UTC" in ctx
    # double press (Slack retry / impatient tap): same state, nothing re-edited
    again = _click(aid, "answer")
    assert again.state == "pending_text" and len(_updates(w)) == 1


def test_cancel_button_restores_and_is_idempotent(env, cards_on):  # noqa: F811
    fr, w = env
    w.dec(9, dtype="open_question", source="question:squad")
    aid = _card(fr, w, 9, "question")
    _click(aid, "answer")
    res = _click(aid, "cancel")
    assert res.state == "cancelled" and "cancelled" in res.reply
    assert fr.ctx[(T, "alex")]["pending_input"] is None
    assert _btn_ids(_updates(w)[-1]["blocks"]) == ["sqa_answer"]       # buttons back
    assert _click(aid, "cancel").state == "cancelled"                  # second press: harmless
    assert fr.actions[aid]["state"] == "open" and w.calls == []


def test_answer_on_another_card_reopens_the_first(env, cards_on):  # noqa: F811
    fr, w = env
    w.dec(9, dtype="open_question", source="question:squad")
    w.dec(10, dtype="open_question", source="question:squad")
    a1, a2 = _card(fr, w, 9, "question"), _card(fr, w, 10, "question")
    _click(a1, "answer")
    _click(a2, "answer")
    ups = _updates(w)
    first = [u for u in ups if u["ts"] == "9.0"]
    assert _btn_ids(first[-1]["blocks"]) == ["sqa_answer"]             # a1 usable again
    assert _btn_ids([u for u in ups if u["ts"] == "10.0"][-1]["blocks"]) == ["sqa_cancel"]
    assert fr.ctx[(T, "alex")]["pending_input"]["action_id"] == a2


@pytest.mark.parametrize("lang,outcome", [("en", "✅ OK — recommendation kept by Alex"),
                                          ("ar", "✅ موافق — مشي الشغل بالتوصية من Alex")])
def test_arch_ok_shows_working_then_outcome(env, lang, outcome):  # noqa: F811
    fr, w = env
    _arch_dec(w, 9)
    aid = _card(fr, w, 9, "arch", lang=lang)
    res = _click(aid, "keep")
    assert res.state == "done" and w.calls == [("answer", "ini_x 9 ok", "slack", "alex")]
    ups = _updates(w)
    assert len(ups) == 3
    assert "⏳ Alex" in _ctx_texts(ups[0]["blocks"]) and _btn_ids(ups[0]["blocks"]) == []
    assert outcome in _ctx_texts(ups[1]["blocks"]) and _btn_ids(ups[1]["blocks"]) == []
    # 2026-10-27 owner: the decided card keeps ONE button — 🔁 change this decision
    assert outcome in _ctx_texts(ups[2]["blocks"]) and _btn_ids(ups[2]["blocks"]) == ["sqa_reopen"]
    assert _click(aid, "keep").state == "already"                     # double press


def test_arch_question_is_answered_never_recorded(env, cards_on, monkeypatch):  # noqa: F811
    from initiatives import clarify
    from initiatives import store as istore
    fr, w = env
    _wa_user(fr)
    _arch_dec(w, 9)
    aid = _card(fr, w, 9, "arch", lang="ar")
    monkeypatch.setattr(istore, "get", lambda t, i: {"id": i, "name": "Funnels"})

    async def explain(**kw):
        return "لأن Backend V1 هو المكان اللي قلت عنه."
    monkeypatch.setattr(clarify, "answer_decision_question", explain)
    monkeypatch.setattr(clarify, "reask_line", lambda d, i, lang: "↩️ القرار لسا مفتوح.")
    assert _click(aid, "ask").state == "pending_text"
    from tests.test_chat_ux_p1 import _consume
    reply = _consume("ليش مش FunnelsBack")
    assert "تفسيري" in reply and w.calls == []
    assert w.decisions[9]["status"] == "proposed" and fr.actions[aid]["state"] == "open"
    assert _btn_ids(_updates(w)[-1]["blocks"]) == ["sqa_keep", "sqa_change", "sqa_ask",
                                                   "sqa_details"]








def test_repo_fakes_still_cover_pending_api():
    for name in ("ctx_get", "ctx_set_pending", "ctx_clear_pending", "get_action"):
        assert hasattr(repo, name)
