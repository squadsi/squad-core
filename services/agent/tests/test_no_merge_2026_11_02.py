"""2026-11-02 18:17 / 18:21 (owner, acmev1 PR #78): «⏭️ اعتبرها خلصت بلا merge».
initiatives/no_merge.py — owner-only, 2nd-tap confirm, status merged + accepted_without_merge,
PR closed with a comment (or kept open: never a zombie), merge card says when nothing waits.
Synthetic data only."""
from __future__ import annotations

import asyncio
import json

import pytest

from initiatives import env_run, no_merge
from initiatives import merge_batch_card as mbc
from initiatives import step_bounds as sb

PR = "https://github.com/Acme/acmev1/pull/78"
ES = {"id": 114, "epic_id": 31, "initiative_id": "ini_f", "phase_id": 56, "status": "pr_open",
      "title": "Rehearse the migration on a production-data copy", "pr_urls": [PR], "repo": "V1",
      "brief": "Run it on staging."}
DEP = {"id": 115, "epic_id": 31, "initiative_id": "ini_f", "status": "planned", "pr_urls": [],
       "title": "Add a Main App acceptance check", "depends_on": [ES["title"]], "repo": "App",
       "brief": "Use scripts/check_pages.py from the rehearsal."}


def plain(s: str) -> str:
    return "".join(ch for ch in s or "" if ch not in "\u200f\u200e\u2066\u2067\u2068\u2069")


@pytest.fixture
def events(monkeypatch):
    from initiatives import plan_store
    ev: list = []

    def event(epic_id, kind, data):
        ev.append({"epic_id": epic_id, "kind": kind, "data_json": json.loads(json.dumps(data)),
                   "ts": None})

    def events_for(ids, kind):
        ids = {int(i) for i in ids}
        return [e for e in ev if e["kind"] == kind and int(e["epic_id"]) in ids]
    monkeypatch.setattr(plan_store, "event", event)
    monkeypatch.setattr(plan_store, "events_for", events_for)
    return ev


@pytest.fixture
def world(events, monkeypatch):
    import db
    from initiatives import execution, plan_store
    sql, audit, closed, ticks = [], [], [], []

    class DB:
        def execute(self, q, args=()):
            sql.append((q, args))
            return 1
    monkeypatch.setattr(plan_store, "_db", lambda: DB())
    monkeypatch.setattr(db, "execute", lambda q, a=(): audit.append((q, a)) or 1)
    monkeypatch.setattr(plan_store, "epic_spec", lambda t, i: dict(ES))
    monkeypatch.setattr(execution, "initiator", lambda t, iid: "usr_owner")
    monkeypatch.setattr(execution, "schedule_tick", lambda *a, **k: ticks.append(k))
    monkeypatch.setattr(sb, "_close_pr", lambda t, item, c: closed.append((item, c)) or True)
    return {"sql": sql, "audit": audit, "closed": closed, "ticks": ticks, "events": events}


def test_owner_only(world):
    out = no_merge.accept("t", "ini_f", 114, {"id": "usr_other"}, close_pr=True)
    assert out == {"ok": False, "closed": [], "why": "not_owner"} and not world["sql"]


def test_accept_closes_pr_records_and_unblocks(world):
    out = no_merge.accept("t", "ini_f", 114, {"id": "usr_owner", "name": "Alex"}, close_pr=True,
                          channel="slack")
    assert out["ok"] and out["closed"] == [PR]
    assert "status = 'merged'" in world["sql"][0][0]                  # DONE → dependants unblock
    ev = [e["data_json"] for e in world["events"] if e["kind"] == no_merge.EV][0]
    assert ev["by"] == "usr_owner" and ev["close_pr"] is True and ev["prs"] == [PR]
    q, a = world["audit"][0]
    assert "project.step_accepted_without_merge" in q and a[1] == "usr_owner"
    item, comment = world["closed"][0]
    assert item["repo"] == "Acme/acmev1" and item["number"] == 78
    assert "سكّرها صاحب المشروع: الخطوة اعتُبرت خالصة بلا merge" in comment
    assert world["ticks"]
    assert no_merge.display({**ES, "status": "merged"}, "ar") == "✅ خلصت بلا merge"


def test_keep_open_is_never_a_zombie(world):
    no_merge.accept("t", "ini_f", 114, {"id": "usr_owner"}, close_pr=False)
    assert not world["closed"]
    steps = [{**ES, "status": "merged"}]
    pr = {"html_url": PR, "number": 78, "repo": "Acme/acmev1", "user": "squadcode[bot]",
          "head": "squadcode/20261102-180926-rollback"}
    assert sb.zombies([pr], steps) == []
    # without the accept record the same PR IS a zombie (its step is merged)
    world["events"].clear()
    assert len(sb.zombies([pr], steps)) == 1


def test_not_open_refused(world, monkeypatch):
    from initiatives import plan_store
    monkeypatch.setattr(plan_store, "epic_spec", lambda t, i: {**ES, "status": "merged"})
    assert no_merge.accept("t", "ini_f", 114, {"id": "usr_owner"}, close_pr=True)["why"] == "not_open"


def test_needs_files_warning():
    ch = [{"filename": "scripts/check_pages.py", "status": "added"},
          {"filename": "docs/runbook.md", "status": "added"}]
    assert no_merge.needs_files(ES, [ES, DEP], ch) == [DEP["title"]]
    assert no_merge.needs_files(ES, [ES, {**DEP, "brief": "nothing"}], ch) == []
    lines = no_merge._warn_lines([DEP["title"]], "ar")
    assert "تنبيه: الخطوات «Add a Main App acceptance check» بتعتمد على ملفات بهالـPR" in lines[0]


def test_waiting_on_env_run_confirmed_is_empty(events):
    assert [d["id"] for d in no_merge.waiting_on(ES, [ES, DEP])] == [115]
    from initiatives import plan_store
    plan_store.event(31, env_run.EV_DONE, {"epic_spec": 114, "by": "u"})
    assert no_merge.waiting_on(ES, [ES, DEP]) == []


@pytest.mark.parametrize("lang", ["ar", "en"])
def test_merge_card_rec_and_buttons(lang):
    prs = [{"url": PR, "repo": "acmev1", "number": 78, "title": ES["title"], "goal": 3, "es": 114}]
    txt = plain(mbc.card_text({"name": "Funnels"}, prs, lang, waiting={PR: []}))
    if lang == "ar":
        assert "ما في شي بيستنّى هالـPR" in txt and "بكمّل بعد كل دمج" not in txt
    else:
        assert "Nothing is waiting for these PRs" in txt
    busy = plain(mbc.card_text({"name": "Funnels"}, prs, lang, waiting={PR: ["X"]}))
    assert ("بكمّل بعد كل دمج" in busy) if lang == "ar" else ("I continue after each merge" in busy)
    legacy = plain(mbc.card_text({"name": "Funnels"}, prs, lang))       # flag off: unchanged
    assert ("بكمّل بعد كل دمج" in legacy) if lang == "ar" else ("after each merge" in legacy)
    b = no_merge.batch_buttons(prs, lang)
    assert [x.key for x in b] == ["nm1", "rd1", "pz"]     # + 🔁 redo with my note / ⛔ (2026-11-03)
    assert b[0].label == ("⏭️ #78 بلا merge" if lang == "ar" else "⏭️ #78 without merge")
    conf = no_merge.batch_buttons(prs, lang, confirm={"n": 1, "mode": "close"})
    assert [x.key for x in conf] == ["y1", "k1", "back"]
    ctext = plain(mbc.card_text({"name": "F"}, prs, lang, waiting={PR: []},
                                confirm={"n": 1, "mode": "close", "warn": ["S2"]}))
    assert ("أكيد؟ بسكّر الـPR #78" in ctext and "تنبيه" in ctext) if lang == "ar" else (
        "Sure? I close PR #78" in ctext)


@pytest.mark.parametrize("lang", ["ar", "en"])
def test_one_card_snapshot(lang):
    item = no_merge.item_of(ES, PR)
    text, buttons = no_merge.one_card("Funnels", 3, ES, item, lang, env_run=True)
    t = plain(text)
    if lang == "ar":
        assert "الـPR #78 — بدك تدمجه ولا لأ؟" in t and "فيه السكربت والـrunbook" in t
        assert "⏭️ اعتبرها خلصت بلا merge — ما في خطوة بتحتاج ملفاته." in t
        assert [b.label for b in buttons] == ["🔀 بدمجه", "⏭️ اعتبرها خلصت بلا merge (سكّر الـPR)",
                                             "📌 خلّيه مفتوح وكمّل", "🔁 أعد الخطوة مع ملاحظتي",
                                             "⛔ وقّف الهدف"]
    else:
        assert "PR #78 — merge it or not?" in t
    _t, conf = no_merge.one_card("Funnels", 3, ES, item, lang, env_run=True, confirm="open")
    assert [b.key for b in conf] == ["k1", "y1", "back"]


def _a(kind):
    return {"id": "sqa_1", "kind": kind}


def test_typed_phrase():
    for s in ("اعتبر الخطوة خلصت بلا merge", "خلصت بدون دمج", "/step done-no-merge 78",
              "mark it done without merging"):
        assert no_merge.is_phrase(s), s
    assert not no_merge.is_phrase("merge it please")


def test_spec_run_card_has_no_merge_button_and_answer(world, monkeypatch):
    from chat import actions, cards
    from initiatives import store
    labels = [b.label for b in cards.BUTTONS["spec_run"]]
    assert "⏭️ Mark done without merging" in labels
    assert cards.AR_LABELS["⏭️ Mark done without merging"] == "⏭️ اعتبرها خلصت بلا merge"
    assert actions.command_for("spec_run", "nomerge", "ini", 9) == ("answer", "ini 9 nomerge")
    from initiatives import plan_store
    monkeypatch.setattr(plan_store, "epic_spec", lambda t, i: {**ES, "status": "blocked"})
    monkeypatch.setattr(plan_store, "record_note", lambda **k: 1)
    monkeypatch.setattr(store, "_load", lambda v: v)
    q = {"id": 1, "subject_key": "114", "raci_snapshot": {env_run.SNAP_KEY: {"prs": [PR]}}}
    assert env_run.on_answer("t", "ini_f", q, "nomerge", "usr_owner") == {"owner_run_confirmed": 114}
    done = [e["data_json"] for e in world["events"] if e["kind"] == env_run.EV_DONE][0]
    assert done["nomerge"] is True


def test_ui_kinds_wired():
    from chat import ui
    assert {"no_merge", "merge_batch"} <= set(ui.UI_KINDS) and "merge_batch" in ui.REUSABLE_KINDS
