"""test_pr_triage_2026_11_01 — Squad handles its own stray / stale PRs (owner).

* the goal cleanliness check counts only the project's own PRs (or PRs touching
  the goal's files) — Squad's old unrelated PRs never block "clean";
* a stale Squad PR (dead request / session / project, or > 14 days without
  activity) lands on ONE grouped card to its owner — 🗑️ سكّر · 📌 خلّيه ·
  🔁 حوّله لطلب جديد per PR / per repo group + «سكّر الكل» behind a confirmation;
* nothing is ever closed without the person's click / typed choice; weekly at
  most; a terminated project asks once.
"""
from __future__ import annotations

import asyncio
import importlib.util
import pathlib
from datetime import datetime, timedelta, timezone

import pytest

from initiatives import pr_triage as T
from initiatives import step_bounds as SB

NOW = datetime(2026, 11, 1, 8, 0, tzinfo=timezone.utc)
BOT = "squadcodeai[bot]"


def _pr(n, repo="Acme/acmev1", days=60, title="Squad · بناء اشتراكات Stripe", user=BOT,
        head=None):
    ts = (NOW - timedelta(days=days)).isoformat()
    return {"number": n, "html_url": f"https://github.com/{repo}/pull/{n}", "user": user,
            "head": head or f"squadcode/x-{n}", "repo": repo, "title": title,
            "created_at": ts, "updated_at": ts}


# ── stale rules ─────────────────────────────────────────────────────────

def test_stale_why_rules():
    fresh = _pr(1, days=2)
    assert T.stale_why(fresh, {"spec_state": "completed"}, NOW) == []
    assert [w["code"] for w in T.stale_why(fresh, {"spec_state": "cancelled"}, NOW)] == \
        ["spec_cancelled"]
    assert [w["code"] for w in T.stale_why(fresh, {"session_state": "failed"}, NOW)] == \
        ["session_failed"]
    ended = T.stale_why(fresh, {"ini_status": "cancelled", "ini_name": "Funnels"}, NOW)
    assert ended[0] == {"code": "project_ended", "name": "Funnels"}
    old = T.stale_why(_pr(2, days=40), {"spec_state": "completed"}, NOW)
    assert old == [{"code": "idle", "days": 40}]
    # 14 days exactly is not stale yet; a comment yesterday resets the clock
    assert T.stale_why(_pr(3, days=14), {}, NOW) == []
    p = _pr(4, days=40)
    p["updated_at"] = (NOW - timedelta(days=1)).isoformat()
    assert T.stale_why(p, {}, NOW) == []


def test_select_filters_ours_handled_snoozed():
    prs = [_pr(57), _pr(56, user="alex"), _pr(55, head="feature/x"), _pr(54), _pr(53), _pr(52)]
    handled = {prs[3]["html_url"]: {"state": "closed"},
               prs[4]["html_url"]: {"state": "snoozed", "snooze_until": NOW + timedelta(days=3)},
               prs[5]["html_url"]: {"state": "snoozed", "snooze_until": NOW - timedelta(days=1)}}
    items = T.select(prs, {}, handled, NOW)
    assert [i["number"] for i in items] == [57, 52]     # not someone else's, not handled
    assert items[0]["title"] == "بناء اشتراكات Stripe"   # the "Squad ·" tag dropped
    assert items[0]["age"] == 60


def test_select_project_scope_lists_live_prs_of_that_project():
    p = _pr(9, days=2)
    assert T.select([p], {}, {}, NOW) == []
    items = T.select([p], {}, {}, NOW, project_urls={p["html_url"]})
    assert items and items[0]["whys"] == [{"code": "project_open"}]


# ── the card ────────────────────────────────────────────────────────────

def _items(n, repos=("Acme/acmev1",)):
    prs = [_pr(100 + i, repo=repos[i % len(repos)]) for i in range(n)]
    orig = {p["html_url"]: {"spec_state": "failed", "request": "أريد نظام CRM للعملاء"} for p in prs}
    return sorted(T.select(prs, orig, {}, NOW), key=lambda i: i["number"])


def test_card_text_arabic_has_title_repo_age_request_why():
    items = _items(2)
    txt = T.card_text(items, "ar")
    assert "🧹 PRs قديمة من Squad — 2" in txt
    assert "ما رح سكّر شي لحالي" in txt
    assert "📦 acmev1 (2)" in txt
    assert "#101 «بناء اشتراكات Stripe» — عمره 60 يوم" in txt
    assert "الطلب: «أريد نظام CRM للعملاء»" in txt
    assert "ليش: الطلب تبعه فشل · ما في commit ولا تعليق من 60 يوم" in txt
    assert "سكّر 3 · خلّيه 3 · حوّل 3" in txt


def test_buttons_per_item_small_batch():
    items = _items(3)
    bs = T.card_buttons(items, "ar")
    assert [b.key for b in bs] == ["c1", "k1", "n1", "c2", "k2", "n2", "c3", "k3", "n3", "all"]
    labels = [b.label for b in bs]
    assert labels[0] == "🗑️ سكّر 1" and labels[1] == "📌 خلّيه 1" and \
        labels[2] == "🔁 حوّله لطلب جديد 1" and labels[-1] == "🗑️ سكّر الكل (3)"


def test_buttons_per_group_big_batch_and_slack_cap():
    items = _items(30, repos=("A/v1", "A/ai", "A/app", "A/v2", "A/landing", "A/fb", "A/ff"))
    bs = T.card_buttons(items, "ar")
    keys = [b.key for b in bs]
    assert len(bs) <= 25 and keys[-1] == "all"
    assert "gc1" in keys and "gk1" in keys and "gn1" not in keys   # 🔁 only on a one-PR group
    assert not any(k[0] in "ckn" and k[1:].isdigit() for k in keys)


def test_buttons_after_handled_and_confirm():
    items = _items(2)
    done = {items[0]["url"]: "closed"}
    assert [b.key for b in T.card_buttons(items, "ar", done=done)] == ["c2", "k2", "n2", "all"]
    assert "🗑️ تسكّر (الفرع باقي)" in T.card_text(items, "ar", done=done)
    conf = T.card_buttons(items, "ar", confirm_all=True)
    assert [b.key for b in conf] == ["all_yes", "all_no"] and conf[0].style == "danger"
    assert "أكيد بدك تسكّر" in T.card_text(items, "ar", confirm_all=True)
    assert T.card_buttons(items, "ar", done={i["url"]: "closed" for i in items}) == []


def test_targets_mapping():
    items = _items(3)
    assert T.targets(items, "c2") == ("close", [1])
    assert T.targets(items, "k3") == ("keep", [2])
    assert T.targets(items, "n1") == ("new", [0])
    assert T.targets(items, "all") == ("confirm", [0, 1, 2])
    assert T.targets(items, "all_yes") == ("close", [0, 1, 2])
    assert T.targets(items, "all_no") == ("back", [])
    assert T.targets(items, "c9") == ("", [])
    assert T.targets(items, "c1", {items[0]["url"]: "closed"}) == ("", [])
    assert T.targets(items, "gc1") == ("close", [0, 1, 2])
    assert T.targets(items, "gn1") == ("", [])            # a new request from 3 PRs: no


def test_parse_typed_and_cleanup_phrases():
    assert T.parse_typed("سكّر 3") == ("close", [3])
    assert T.parse_typed("خلّيه ٢") == ("keep", [2])
    assert T.parse_typed("حوّل 1، 4") == ("new", [1, 4])
    assert T.parse_typed("close 2, 5") == ("close", [2, 5])
    assert T.parse_typed("سكّر الباب") is None
    for s in ("نضّف", "نضّف الـPRs", "نظف الPRs", "/prs", "clean it up", "clean up the stale PRs",
              "close the stray PRs", "نضّف!"):
        assert T.is_cleanup_phrase(s), s
    for s in ("نضّف الكود من الأخطاء وزيد تست", "clean up the login page css", "", "hello"):
        assert not T.is_cleanup_phrase(s), s


def test_close_comment_keeps_branch_and_names_who():
    it = _items(1)[0]
    c = T.close_comment(it, "Alex")
    assert "at Alex's request" in c and "the branch `squadcode/x-100` stays" in c
    assert "reopened" in c


# ── fakes for the IO paths ──────────────────────────────────────────────

class _FakeDB:
    def __init__(self):
        self.items: dict = {}
        self.cards: list = []

    def fetch_all(self, sql, params=()):
        if "FROM pr_triage_items" in sql:
            return [dict(pr_url=u, **v) for u, v in self.items.items()]
        return []

    def fetch_one(self, sql, params=()):
        if "pr_triage_cards" in sql and "max(sent_at)" in sql:
            ts = [c["sent_at"] for c in self.cards if c["user_id"] == params[1]
                  and c["trigger"] == "weekly"]
            return {"t": max(ts) if ts else None}
        if "pr_triage_cards" in sql:
            return {"x": 1} if any(c["scope"] == params[1] for c in self.cards) else None
        if "owner_id FROM tenants" in sql:
            return {"owner_id": "u1"}
        return None

    def execute(self, sql, params=()):
        if sql.startswith("INSERT INTO pr_triage_items"):
            url, state = params[1], params[4]
            cur = self.items.get(url)
            if cur and cur["state"] in ("closed", "converted", "closing"):
                return 0
            self.items[url] = {"state": state, "snooze_until": None}
            return 1
        if sql.startswith("UPDATE pr_triage_items"):
            to, _t, url, frm = params
            if self.items.get(url, {}).get("state") == frm:
                self.items[url]["state"] = to
            return 1
        if sql.startswith("DELETE FROM pr_triage_items"):
            if self.items.get(params[1], {}).get("state") == "closing":
                self.items.pop(params[1])
            return 1
        if sql.startswith("INSERT INTO pr_triage_cards"):
            self.cards.append({"user_id": params[1], "trigger": params[3], "scope": params[4],
                               "sent_at": NOW})
            return 1
        return 0


class _Here:
    tenant_id, user_id, channel, phone, chat_id, lang = "t1", "u1", "slack", "u1", "D1", "ar"


@pytest.fixture
def fake(monkeypatch):
    db = _FakeDB()
    monkeypatch.setattr(T, "_db", lambda: db)
    closed = []
    monkeypatch.setattr(SB, "_close_pr", lambda tid, it, comment: closed.append(
        (it["number"], comment)) or True)
    monkeypatch.setattr(T, "_audit", lambda *a, **k: None)
    monkeypatch.setattr(T, "_refresh_done_cards", lambda tid: None)
    refreshed = []

    async def _refresh(tid, a, data, lang, **kw):
        refreshed.append(kw.get("confirm_all", False))
    monkeypatch.setattr(T, "_refresh", _refresh)
    return {"db": db, "closed": closed, "refreshed": refreshed}


def test_click_close_keep_and_double_click(fake):
    items = _items(3)
    a, data, user = {"id": "aid1"}, {"items": items}, {"id": "u1", "name": "Alex"}
    out = asyncio.run(T.click(_Here(), user, a, "c1", data))
    assert "acmev1#100 تسكّر" in out and fake["closed"][0][0] == 100
    assert "at Alex's request" in fake["closed"][0][1]
    assert fake["db"].items[items[0]["url"]]["state"] == "closed"
    again = asyncio.run(T.click(_Here(), user, a, "c1", data))
    assert "انعمل قبل" in again and len(fake["closed"]) == 1      # never twice
    out = asyncio.run(T.click(_Here(), user, a, "k2", data))
    assert "خلّيناه" in out and fake["db"].items[items[1]["url"]]["state"] == "snoozed"
    assert len(fake["closed"]) == 1


def test_close_all_needs_confirmation(fake):
    items = _items(3)
    a, data, user = {"id": "aid1"}, {"items": items}, {"id": "u1", "name": "Alex"}
    out = asyncio.run(T.click(_Here(), user, a, "all", data))
    assert "أكيد" in out and fake["closed"] == [] and fake["refreshed"] == [True]
    asyncio.run(T.click(_Here(), user, a, "all_no", data))
    assert fake["closed"] == []
    asyncio.run(T.click(_Here(), user, a, "all_yes", data))
    assert sorted(n for n, _c in fake["closed"]) == [100, 101, 102]


def test_failed_close_changes_nothing(fake, monkeypatch):
    monkeypatch.setattr(SB, "_close_pr", lambda *a: False)
    items = _items(1)
    out = asyncio.run(T.click(_Here(), {"id": "u1", "name": "N"}, {"id": "a"}, "c1",
                              {"items": items}))
    assert "ما قدرت سكّره" in out and items[0]["url"] not in fake["db"].items


def test_convert_starts_a_new_request(fake, monkeypatch):
    from chat import ui
    started = []
    monkeypatch.setattr(ui, "run_task", lambda origin, text: started.append(text))
    items = _items(1)
    out = asyncio.run(T.click(_Here(), {"id": "u1", "name": "N"}, {"id": "a"}, "n1",
                              {"items": items}))
    assert "طلب جديد" in out and started and items[0]["url"] in started[0]
    assert fake["closed"] == []                     # the old PR stays open


def test_weekly_never_closes_and_is_weekly_at_most(fake, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("the weekly batch must never close a PR")
    monkeypatch.setattr(SB, "_close_pr", boom)
    items = _items(2)
    for i in items:
        i["recipient"] = "u1"
    monkeypatch.setattr(T, "scan", lambda tid, **kw: [dict(i) for i in items])
    from initiatives import store
    monkeypatch.setattr(store, "get_user", lambda uid, tid=None: {"id": uid, "name": "Alex"})
    sent = []

    async def _send(tid, user, its, **kw):
        sent.append((user["id"], len(its), kw.get("trigger")))
        fake["db"].cards.append({"user_id": user["id"], "trigger": "weekly", "scope": None,
                                 "sent_at": NOW})
        return {"sent": True, "action_id": "a1"}
    monkeypatch.setattr(T, "send", _send)
    r1 = asyncio.run(T.weekly("t1", now=NOW))
    assert r1["cards"] == 1 and sent == [("u1", 2, "weekly")]
    r2 = asyncio.run(T.weekly("t1", now=NOW + timedelta(days=3)))
    assert r2["cards"] == 0 and r2["skipped"] == 1
    r3 = asyncio.run(T.weekly("t1", now=NOW + timedelta(days=8)))
    assert r3["cards"] == 1


def test_project_end_asks_once(fake, monkeypatch):
    items = _items(1)
    monkeypatch.setattr(T, "scan", lambda tid, **kw: [dict(i) for i in items])
    from initiatives import store
    monkeypatch.setattr(store, "get_user", lambda uid, tid=None: {"id": uid or "u9"})
    sent = []

    async def _send(tid, user, its, **kw):
        sent.append(kw)
        fake["db"].cards.append({"user_id": user["id"], "trigger": "project_end",
                                 "scope": kw["scope"], "sent_at": NOW})
        return {"sent": True}
    monkeypatch.setattr(T, "send", _send)
    asyncio.run(T.on_project_end("t1", "ini_x", {"id": "u1"}))
    asyncio.run(T.on_project_end("t1", "ini_x", {"id": "u1"}))
    assert len(sent) == 1 and sent[0]["scope"] == "project:ini_x"
    assert sent[0]["trigger"] == "project_end"


# ── goal cleanliness (step_bounds.zombies) ──────────────────────────────

def test_unrelated_old_prs_do_not_block_clean():
    steps = [{"id": 84, "title": "s", "status": "merged",
              "pr_urls": ["https://github.com/Acme/acmeAI/pull/18"]}]
    prs = [_pr(18, repo="Acme/acmeAI"), _pr(9, repo="Acme/acmeAI"),
           _pr(57)]
    z = SB.zombies(prs, steps, {})
    assert [x["number"] for x in z] == [18]       # its step's PR (merged step) — as before
    assert SB.hygiene_verdict({"zombies": [x for x in z if x["number"] != 18]})["ok"]
    z = SB.zombies(prs, steps, {}, {prs[1]["html_url"]: "it changes the goal's files (a.py)"})
    assert [x["number"] for x in z] == [18, 9] and "goal's files" in z[1]["why"]


def test_related_prs_own_project_or_same_files(monkeypatch):
    prs = [_pr(9, repo="A/ai"), _pr(10, repo="A/ai"), _pr(11, repo="A/ai")]
    monkeypatch.setattr(T, "project_urls", lambda tid, iid: {prs[0]["html_url"]})
    files = {prs[1]["html_url"]: [{"filename": "src/funnel.py"}],
             prs[2]["html_url"]: [{"filename": "src/other.py"}]}
    out = SB.related_prs("t1", {"id": "ini_x"}, [], prs, {}, {("a/ai", "src/funnel.py")},
                         lambda u: files.get(u) or [])
    assert set(out) == {prs[0]["html_url"], prs[1]["html_url"]}
    assert "this project" in out[prs[0]["html_url"]]


# ── wiring ──────────────────────────────────────────────────────────────

def test_ui_kind_is_reusable_and_routed():
    from chat import ui
    assert "pr_triage" in ui.UI_KINDS and "pr_triage" in ui.REUSABLE_KINDS
    assert 'if kind == "pr_triage"' in pathlib.Path(ui.__file__).read_text()


def test_done_texts_shape():
    from initiatives import done_refresh
    ini = {"id": "ini_1", "name": "Acme"}
    m = {"outcome": "funnels work", "acceptance": ["a"], "specs": []}
    tx = done_refresh.texts(ini, m, run_on=False, run=None, hy={})
    # 2026-11-02: the card is the shared layout (chat/card_layout.py)
    assert tx["card_en"].startswith("🏁 Goal done?")
    # 2026-11-04 no real run -> «not checked» + the manual checklist
    assert "Check it yourself" in tx["card_en"] and "☐ a" in tx["card_en"]
    assert "الهدف خلص؟" in tx["card_ar"] and "/project" not in tx["card_ar"]
    assert tx["en"].endswith("Is it done? Reply /project approve ini_1, or /project change "
                             "ini_1 <what's missing>.")
    assert "/project approve ini_1" in tx["ar"]


def test_migration_109_shape():
    p = pathlib.Path(T.__file__).resolve().parents[1] / "alembic" / "versions" / "109_pr_triage.py"
    spec = importlib.util.spec_from_file_location("m109", p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    assert (m.revision, m.down_revision) == ("109", "108")
    assert [n for n, _ in m.NEW_TABLES] == ["pr_triage_items", "pr_triage_cards"]
    assert all("IF NOT EXISTS" in d for _n, d in m.NEW_TABLES)
