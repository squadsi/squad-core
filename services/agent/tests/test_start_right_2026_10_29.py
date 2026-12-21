"""test_start_right_2026_10_29 — Phase 2 "start right" (owner approval 2026-10-29 18:08).

Acme Funnels forensics §1 / §5.1 / §5.5: the kickoff built a funnel builder
in two empty repos although the Main App and Backend V1 already had one, the
customer's REASONING.md §4.4 forbade exactly that, the 370-item inventory was
accepted in 9 s, and 11 plan assumptions were approved in bulk with the plan.

  6. existing capability → ONE blocking «♻️ نطوّر الموجود ولا نبني جديد؟» card;
     sheet / plan held until answered; the answer binds UI + features + storage.
  7. customer guidance files → rules; a conflicting sheet / plan → its own card;
     a plan breaking a followed rule fails validation.
  8. inventory review: ~10 key items need an explicit decision each; > 50 items
     accepted in < 30 s → 'unreviewed', surfaced on the plan.
  9. plan assumptions → 🔎 automated pre-check or ❓ owner question (one at a
     time) before the dependent steps; never approved in bulk.

Synthetic fixtures only (no customer content).
"""
from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timedelta, timezone

import pytest

from initiatives import (
    assumption_check as ac,
)
from initiatives import (
    inventory_focus as ifc,
)
from initiatives import (
    start_check as sc,
)
from initiatives import (
    store,
)

T, IID = "tenant_s", "ini_s1"
REPOS = [
    {"project_id": "p_app", "name": "Shop Main App", "github": ["org/shopapp"]},
    {"project_id": "p_v1", "name": "Shop Backend V1", "github": ["org/shopv1"]},
    {"project_id": "p_fb", "name": "FunnelsBack", "github": ["org/funnelsback"]},
    {"project_id": "p_ff", "name": "Funnels Front", "github": ["org/funnelsfront"]},
    {"project_id": "p_ai", "name": "Shop AI Project", "github": ["org/shopai"]},
]


def _run(coro):
    return asyncio.run(coro)


def _atlas():
    app = [{"kind": "file", "name": f"c{i}",
            "file_path": f"src/app/views/admin/funnel-builder/step{i}/step{i}.component.ts"}
           for i in range(8)]
    app += [{"kind": "file", "name": "x",
             "file_path": "src/app/views/admin/funnel-builder/step1/step1.component.spec.ts"},
            {"kind": "route", "name": "funnels", "file_path": "src/app/admin-routing.module.ts"},
            {"kind": "route", "name": "funnel-editor", "file_path": "src/app/admin-routing.module.ts"},
            {"kind": "route", "name": "funnel-analytics",
             "file_path": "src/app/admin-routing.module.ts"}]
    v1 = [{"kind": "endpoint", "name": f"GET v1/funnels/{{id}}/r{i}",
           "file_path": "API/Controllers/FunnelsController.cs"} for i in range(9)]
    v1 += [{"kind": "db_table", "name": "DEF_Funnels", "file_path": "Data/Model.cs"}]
    fb = [{"kind": "file", "name": "p", "file_path": "FunnelsBack.Api/Program.cs"}]
    return {"p_app": app, "p_v1": v1, "p_fb": fb, "p_ff": []}


# ── 6. existing capability ────────────────────────────────────────────────

def test_capability_noun_from_arabic_request_drops_tenant_words():
    texts = ["Shop Funnels", "يقدر صاحب الأكاديمية يبني قمعات بيعية ويستخدم Magic Block",
             "بناء قمعات في FunnelsBack"]
    assert sc.capability_nouns(texts, REPOS)[0] == "funnel"
    assert "shop" not in sc.capability_nouns(texts, REPOS)


def test_summarize_counts_components_routes_endpoints_and_ignores_repo_named_folders():
    cap = sc.summarize("funnel", _atlas(), REPOS)
    by = {r["name"]: r for r in cap["repos"]}
    app, v1 = by["Shop Main App"], by["Shop Backend V1"]
    assert app["counts"]["components"] == 8 and app["counts"]["ui_routes"] == 3
    assert app["area"] == "src/app/views/admin/funnel-builder"
    assert "ui" in app["layers"] and app["substantial"]
    assert v1["counts"]["endpoints"] == 9 and "storage" in v1["layers"] and v1["substantial"]
    # FunnelsBack.Api/Program.cs is 'funnel' only by the repo's own folder name
    assert "FunnelsBack" not in by
    # tests never count
    assert all(".spec." not in p for p in app["key_paths"])
    assert cap["substantial"] and cap["repos"][0]["substantial"]


def test_capability_card_arabic_lists_what_exists_and_recommends_extend():
    cap = sc.summarize("funnel", _atlas(), REPOS)
    c = sc.capability_card(cap, lang="ar", stage="kickoff")
    assert c["ar"].startswith("♻️ نطوّر الموجود ولا نبني جديد؟")
    assert "Shop Main App — src/app/views/admin/funnel-builder" in c["ar"]
    assert "8 component" in c["ar"] and "9 endpoint" in c["ar"]
    assert "قبل ما أكتب ورقة المشروع" in c["ar"] and c["recommended"] == "extend"
    assert "step0.component.ts" in c["details_ar"] and "GET v1/funnels" in c["details_ar"]
    snap = sc.capability_snapshot(cap, c, stage="kickoff")
    assert snap["reuse"]["repos"] == ["Shop Main App", "Shop Backend V1"]   # → ♻️/➕/🆕 card
    assert snap["arch"]["cat"] == "reuse_funnel" and snap["q"]["v"] == 2
    from chat import cards
    assert cards.decision_kind({"source": "question:squad", "subject_kind": "architecture",
                                "raci_snapshot": snap}) == "reuse"


def test_nothing_substantial_no_card():
    rows = {"p_app": [{"kind": "file", "name": "a", "file_path": "src/funnel.ts"}]}
    assert not sc.summarize("funnel", rows, REPOS)["substantial"]


def _cap_binding(choice="extend"):
    return {"noun": "funnel", "choice": choice, "repos": ["Shop Main App", "Shop Backend V1"],
            "layers": {}, "id": 301}


def test_binding_extend_rejects_ui_feature_and_storage_elsewhere():
    specs = [{"title": "Funnel list page", "brief": "Build the funnel list page", "repo": "Funnels Front"},
             {"title": "POST /funnels", "brief": "Add an endpoint to create a funnel",
              "repo": "FunnelsBack"},
             {"title": "Funnel table", "brief": "Create a Funnels table + migration",
              "repo": "FunnelsBack"},
             {"title": "Extend the builder", "brief": "Add a step type to the funnel builder",
              "repo": "Shop Main App"}]
    errs = sc.capability_problems(specs, _cap_binding(), REPOS)
    assert len(errs) == 3
    assert "UI" in errs[0] and "Funnels Front" in errs[0] and "#301" in errs[0]
    assert "storage" in errs[2]
    assert sc.capability_problems(specs, _cap_binding("new"), REPOS) == []


def test_binding_from_rows_and_lines():
    rows = [{"id": 301, "outcome": "answer: extend", "raci_snapshot": {"arch": {
        "cat": "reuse_funnel", "choice": "extend",
        "reuse": {"noun": "funnel", "repos": ["Shop Main App"], "choice": "extend"},
        "start": {"kind": "capability", "layers": {"ui": ["Shop Main App"]}}}}},
        {"id": 302, "outcome": "answer: ok", "raci_snapshot": {"arch_accepted": True, "arch": {
            "cat": "rule_r1", "start": {"kind": "rule", "rule": {"id": "r1", "label": "R.md §4.4",
                                                                  "text": "no scaffolding"}}}}},
        {"id": 303, "outcome": "answer: build it there anyway, it's a pilot",
         "raci_snapshot": {"arch": {"cat": "rule_r2", "start": {"kind": "rule", "rule": {
             "id": "r2", "label": "R.md §4.6", "text": "no endpoints in Main App"}}}}}]
    b = sc.binding_from(rows)
    assert b["capability"]["choice"] == "extend" and b["capability"]["id"] == 301
    assert b["rules"]["r1"]["resolution"] == "follow"
    assert b["rules"]["r2"]["resolution"] == "exception"
    lines = sc.binding_lines(b, "ar")
    assert lines[0].startswith("قرار ملزم (#301)") and "UI, the features AND the data" in lines[0]
    assert any("استثناء" in x and "pilot" in x for x in lines)


# ── 7. guidance rules ─────────────────────────────────────────────────────

REASONING = """# REASONING.md

## 4. Common Mistakes to Avoid

1. **Treating V1 and V2 as duplicates.** Check which API the frontend calls.
4. **Scaffolding into FunnelsBack / Funnels Front** because the names match "funnel". They're
   empty with an unconfirmed purpose, and real funnel tooling is in V1.
6. **Adding server logic or endpoints to the Shop Main App.** It is a client.
"""


def _rules():
    return sc.extract_rules([("workspace/REASONING.md", REASONING)])


def test_rules_are_extracted_with_section_numbers():
    rules = _rules()
    labels = [r["label"] for r in rules]
    assert "REASONING.md §4.4" in labels and "REASONING.md §4.6" in labels
    r44 = next(r for r in rules if r["label"] == "REASONING.md §4.4")
    assert r44["head"] == "Scaffolding into FunnelsBack / Funnels Front"


def test_sheet_conflicting_with_rule_44_is_found_and_unrelated_lines_are_not():
    charter = {"scope_in": ["بناء قمعات بيعية لصاحب الأكاديمية في FunnelsBack وFunnels Front",
                            "أخذ نظام التصميم من Shop Main App"],
               "decisions": ["المستخدمين: أصحاب الأكمي"]}
    cfs = sc.conflicts(_rules(), sc.sheet_items(charter), REPOS)
    assert [c["rule"]["label"] for c in cfs] == ["REASONING.md §4.4"]
    assert "FunnelsBack" in cfs[0]["item"]


def test_rule_with_object_needs_the_object():
    rules = [r for r in _rules() if r["label"].endswith("§4.6")]
    assert not sc.conflicts(rules, ["Build the funnel editor UI in Shop Main App"], REPOS)
    assert sc.conflicts(rules, ["Add new endpoints to Shop Main App for funnels"], REPOS)


def test_rule_card_arabic_and_plan_validation_for_followed_rule():
    cf = sc.conflicts(_rules(), ["بناء قمعات في FunnelsBack"], REPOS)[0]
    c = sc.rule_card(cf, lang="ar", stage="kickoff")
    assert c["ar"].startswith("📏 هاد بيخالف قاعدة من ملفات الإرشاد عندك (REASONING.md §4.4)")
    assert "ورقة المشروع بتقول" in c["ar"]
    snap = sc.rule_snapshot(cf, c, stage="kickoff")
    from chat import cards
    assert cards.decision_kind({"source": "question:squad", "subject_kind": "architecture",
                                "raci_snapshot": snap}) == "arch"     # ✅ follow / ✏️ exception
    bind = {"rules": {cf["rule"]["id"]: {"resolution": "follow", "rule": cf["rule"], "id": 9}}}
    plan = {"features": [{"milestones": [{"specs": [
        {"title": "Scaffold the API", "brief": "Create the .NET API project", "repo": "FunnelsBack"}]}]}]}
    errs = sc.plan_problems(plan, bind, REPOS)
    assert errs and "REASONING.md §4.4" in errs[0]
    bind["rules"][cf["rule"]["id"]]["resolution"] = "exception"
    assert sc.plan_problems(plan, bind, REPOS) == []


def test_pending_items_asks_capability_first_then_rules_and_respects_exceptions():
    cap = sc.summarize("funnel", _atlas(), REPOS)
    charter = {"version": 1, "scope_in": ["بناء قمعات في FunnelsBack وFunnels Front"]}
    items, found = sc.pending_items(ini={"id": IID}, charter=charter, state={}, stage="kickoff",
                                    lang="ar", plan=None, keys=set(), bind={}, repos=REPOS,
                                    rules=_rules(), cap=cap)
    assert [k for k, *_ in items] == ["start:reuse_funnel",
                                      f"start:rule_{found[0]['rule']['id']}"]
    rid = found[0]["rule"]["id"]
    bind = {"capability": {"choice": "extend"},
            "rules": {rid: {"resolution": "exception", "rule": found[0]["rule"]}}}
    items2, _ = sc.pending_items(ini={"id": IID}, charter=charter, state={}, stage="kickoff",
                                 lang="ar", plan=None, keys={"start:reuse_funnel"}, bind=bind,
                                 repos=REPOS, rules=_rules(), cap=None)
    assert items2 == []
    bind["rules"][rid]["resolution"] = "follow"     # followed, but the redraft still breaks it
    items3, _ = sc.pending_items(ini={"id": IID}, charter={**charter, "version": 2}, state={},
                                 stage="kickoff", lang="ar", plan=None,
                                 keys={"start:reuse_funnel", f"start:rule_{rid}"}, bind=bind,
                                 repos=REPOS, rules=_rules(), cap=None)
    assert [k for k, *_ in items3] == [f"start:rule_{rid}_vs2"]


def test_kickoff_vibe_block_is_read_back_as_sources():
    blk = ("[vibe: workspace/REASONING.md § 4. Common Mistakes to Avoid]\n"
           "4. **Scaffolding into FunnelsBack / Funnels Front** because the names match.\n\n"
           "[vibe: workspace/REASONING.md § Data flow]\n- data")
    src = sc.vibe_block_sources(blk)
    assert src[0][0] == "workspace/REASONING.md" and "## 4. Common Mistakes" in src[0][1]
    assert sc.extract_rules(src)[0]["label"] == "REASONING.md §4.4"


# ── the gate: one card at a time, the sheet waits ────────────────────────

class Asks:
    def __init__(self):
        self.calls, self.advanced = [], 0

    async def ask(self, **kw):
        self.calls.append(kw)
        return 400 + len(self.calls)

    async def advance(self, tenant_id, iid, **kw):
        self.advanced += 1
        return 0


def _gate_env(monkeypatch, rows=(), cap="atlas"):
    from initiatives import approvals, question_queue
    a = Asks()
    monkeypatch.setattr(approvals, "ask_open_question", a.ask)
    monkeypatch.setattr(question_queue, "advance", a.advance)
    monkeypatch.setattr(sc, "start_rows", lambda t, i, status=None: [
        r for r in rows if status is None or r.get("status") == status])
    monkeypatch.setattr(sc, "_repos_ctx", lambda t: REPOS)
    monkeypatch.setattr(sc, "guidance_sources", lambda t, i, s=None: [
        ("workspace/REASONING.md", REASONING)])
    monkeypatch.setattr(sc, "atlas_rows", lambda t, pids, term: _atlas() if cap else {})
    return a


INI = {"id": IID, "name": "Shop Funnels", "goal": "يقدر صاحب الأكاديمية يبني قمعات بيعية",
       "status": "kickoff"}
CHARTER = {"version": 1, "goal": "قمعات بيعية",
           "scope_in": ["بناء قمعات بيعية في FunnelsBack وFunnels Front"]}


def test_gate_asks_capability_then_rule_held_and_queued(monkeypatch):
    a = _gate_env(monkeypatch)
    said = []

    async def announce():
        said.append(len(a.calls))
    out = _run(sc.gate(T, INI, charter=CHARTER, state={}, stage="kickoff", lang="ar",
                       announce=announce))
    assert out["held"] and len(out["asked"]) == 2
    assert said == [0]                               # the lead line BEFORE any card
    assert [c["subject_key"] for c in a.calls][0] == "start:reuse_funnel"
    assert all(c["hold"] is True and c["subject_kind"] == "architecture" for c in a.calls)
    assert a.advanced == 1                           # only the head goes on screen
    assert a.calls[0]["question_ar"].startswith("♻️ نطوّر الموجود ولا نبني جديد؟")


def test_gate_while_a_card_is_open_asks_nothing(monkeypatch):
    a = _gate_env(monkeypatch, rows=[{"id": 401, "status": "proposed",
                                      "subject_key": "start:reuse_funnel", "raci_snapshot": {}}])
    out = _run(sc.gate(T, INI, charter=CHARTER, state={}, stage="kickoff", lang="ar"))
    assert out["held"] and out["open"] == [401] and a.calls == []


def test_kickoff_does_not_draft_the_sheet_while_held(monkeypatch):
    from initiatives import kickoff
    from initiatives import kickoff_state as ks

    async def gate(*a, **kw):
        await kw["announce"]()
        return {"held": True, "asked": [401], "open": []}
    monkeypatch.setattr(sc, "gate", gate)
    monkeypatch.setattr(store, "initiative_repos", lambda t, i: [])
    monkeypatch.setattr(store, "save_kickoff", lambda t, i, s: None)
    monkeypatch.setattr(store, "propose_charter", lambda **kw: pytest.fail("sheet proposed"))
    monkeypatch.setattr(ks, "charter_from", lambda state, repos=(): dict(CHARTER))
    from initiatives import charter as chm
    from initiatives import kickoff_context as kc
    monkeypatch.setattr(kc, "scrub_proposals", lambda s: 0)
    monkeypatch.setattr(chm, "validate", lambda c: [])
    sent = []

    async def say(msg):
        sent.append(msg)
    say.where = {"phone": "p", "channel": "telegram", "chat_id": "c"}
    state = {"lang": "ar", "stage": "discuss", "turns": [], "slots": {}}
    _run(kickoff._draft_and_propose(state, {**INI, "tenant_id": T}, "u1", say, ["📝 فهمت: …"]))
    assert len(sent) == 1 and "قبل ورقة المشروع" in sent[0] and sent[0].startswith("📝")
    assert state["stage"] == "discuss" and state["start_where"]["chat_id"] == "c"


class FakeCur:
    def __init__(self, rows):
        self.rows, self.sql, self._r = rows, [], []

    def execute(self, sql, params=None):
        self.sql.append(sql)
        self._r = [r for k, r in self.rows if k in sql][:1]

    def fetchone(self):
        return self._r[0] if self._r else None

    def fetchall(self):
        return self._r


class FakeDB:
    def __init__(self, rows):
        self.cur = FakeCur(rows)

    def get_cursor(self):
        return contextlib.nullcontext(self.cur)


def test_sheet_cannot_be_approved_while_a_start_card_is_open(monkeypatch):
    dec = {"id": 147, "decision_type": "charter_approval", "status": "proposed",
           "raci_snapshot": {"A": "u1"}, "body": {"version": 1}}
    db = FakeDB([("FROM initiatives", {"id": IID, "kind": "continuation", "status": "kickoff"}),
                 ("FROM decision_log", dec)])
    monkeypatch.setattr(store, "_db", lambda: db)
    monkeypatch.setattr(sc, "open_for", lambda t, i: [{"id": 401}])
    with pytest.raises(store.StoreError, match="start_questions_open"):
        store.decide_charter(tenant_id=T, initiative_id=IID, decision_id=147, user_id="u1",
                             approve=True)
    assert not any("UPDATE decision_log SET status = 'active'" in s for s in db.cur.sql)


def test_plan_approval_refused_against_binding(monkeypatch):
    monkeypatch.setattr(sc, "open_for", lambda t, i: [])
    monkeypatch.setattr(sc, "binding", lambda t, i: {"capability": _cap_binding(), "rules": {}})
    monkeypatch.setattr(sc, "_repos_ctx", lambda t: REPOS)
    plan = {"features": [{"milestones": [{"specs": [
        {"title": "Funnel list", "brief": "Build the funnel list page", "repo": "Funnels Front"}]}]}]}
    assert sc.approval_problems(T, IID, plan)
    monkeypatch.setattr(sc, "open_for", lambda t, i: [{"id": 1}])
    assert sc.approval_problems(T, IID, {}) == ["a start decision is still open"]


def test_gates_validate_carries_the_start_binding():
    from initiatives import gates
    plan = {"features": [{"title": "F", "milestones": [{"title": "M", "outcome": "o",
                                                        "acceptance": ["a"], "specs": [
        {"title": "Funnel list", "brief": "Build the funnel list page", "repo": "Funnels Front"}]}]}]}
    v = gates._validate(plan, {}, {"start": {"binding": {"capability": _cap_binding()},
                                             "repos": REPOS}})
    assert not v["ok"] and any("#301" in e for e in v["errors"])


def test_answer_routes_and_follow_up_resumes_kickoff(monkeypatch):
    from initiatives import architecture
    called = {}
    monkeypatch.setattr(store, "update_snapshot", lambda *a, **k: None)
    monkeypatch.setattr(architecture, "_spawn", lambda coro: called.setdefault("spawn", coro))
    q = {"id": 402, "subject_key": "start:rule_r1", "raci_snapshot": {"arch": {
        "cat": "rule_r1", "start": {"kind": "rule", "rule": {"id": "r1"}}}}}
    out = architecture.on_answer(tenant_id=T, initiative_id=IID, question=q, answer="موافق",
                                 user_id="u1")
    assert out["start"] == "rule" and out["resolution"] == "follow"
    called["spawn"].close()

    async def resume(t, i, u):
        called["resumed"] = (t, i, u)
        return True
    from initiatives import question_queue
    monkeypatch.setattr(sc, "open_for", lambda t, i: [])
    monkeypatch.setattr(question_queue, "open_rows", lambda t, i: [])
    monkeypatch.setattr(store, "get", lambda t, i: {"id": i, "status": "kickoff"})
    monkeypatch.setattr(sc, "resume_kickoff", resume)
    _run(sc.follow_up(T, IID, "u1"))
    assert called["resumed"] == (T, IID, "u1")


# ── 8. inventory review ───────────────────────────────────────────────────

def _report(n=60):
    items = [{"key": f"k{i}", "file": f"src/f{i}.ts", "repo": "shopapp", "repo_title": "Shop Main App",
              "role": "test" if i % 7 == 0 else "service", "health": "dead" if i == 3 else "working",
              "relevance": 0.99 - i * 0.005} for i in range(n)]
    return {"items": items, "summary": {"threshold": 0.5}}


def test_top_items_are_the_most_relevant_code_items_with_planned_use():
    top = ifc.top_items(_report(), cap={"choice": "extend", "repos": ["Shop Main App"]})
    assert len(top) == 10 and all(t["role"] != "test" for t in top)
    by = {t["file"]: t["proposed"] for t in top}
    assert by["src/f3.ts"] == "avoid" and by["src/f1.ts"] == "extend"
    assert ifc.top_items(_report())[1]["proposed"] == "reuse"


def test_parse_needs_item_numbers_never_bulk():
    assert ifc.parse("1 نطوّر، 2 نستعمل، ٣-٥ موافق", 10) == {1: "extend", 2: "reuse", 3: "accept",
                                                            4: "accept", 5: "accept"}
    assert ifc.parse("موافق", 10) == {} and ifc.parse("done", 10) == {}
    assert ifc.parse("6 don't use, 7 avoid", 10) == {6: "avoid", 7: "avoid"}


def test_focus_topic_items_by_group_and_finish_takes_squads_recommendation(monkeypatch):
    # 2026-10-31 (owner live): grouped card; «اعتمد»/'done' close it with Squad's
    # recommendation for whatever is still open — never a dead end
    from initiatives import review
    from initiatives import review_state as rs
    rec = []
    monkeypatch.setattr(ifc, "record", lambda t, i, f, u: rec.append(len(f["items"])) or 1)
    rep = _report()
    for i, it in enumerate(rep["items"]):
        it["file"] = f"src/{('Stripe', 'Paypal', 'Upsell')[i % 3]}Thing{i}.ts"
    state = rs.new_state(rep, lang="ar", user_id="u1")
    ifc.attach(state, rep)
    assert state["topics"][1]["kind"] == "focus" and len(ifc.groups(state["focus"])) == 3
    assert review._focus_turn(T, IID, state, "خلصنا", "ar", True, "u1") is None   # not on it yet
    state["idx"] = 1
    msg = review._focus_turn(T, IID, state, "شو يعني هاد", "ar", True, "u1")
    assert "ما فهمت قرار" in msg and rec == []
    msg = review._focus_turn(T, IID, state, "1 نطوّر", "ar", True, "u1")
    assert "✅ قرارك" in msg and rec == []
    assert review._focus_turn(T, IID, state, "اعتمد", "ar", True, "u1") == review.FOCUS_FINISH
    assert rec == [10] and ifc.undecided(state["focus"]) == []
    dec = state["focus"]["decisions"]
    assert any(d.get("default") for d in dec.values()) and any(d.get("explicit") for d in dec.values())


def test_finish_gate_defaults_and_render_topic():
    from initiatives import review_state as rs
    state = rs.new_state(_report(), lang="ar", user_id="u1")
    ifc.attach(state, _report())
    state["idx"] = 1
    txt = rs.render_topic(state, _report(), technical=True)
    assert "🎯 *آخر خطوة قبل الخطة" in txt and "src/f1.ts" not in txt
    assert ifc.finish_gate(state, user_id="u1") == list(range(1, 11))
    assert ifc.finish_gate(state) == []


def test_bulk_accept_too_fast_is_unreviewed_and_shown_on_the_plan():
    t0 = datetime(2026, 10, 26, 23, 22, 52, tzinfo=timezone.utc)
    uv = ifc.speed(t0.isoformat(), 308, now=t0 + timedelta(seconds=9))
    assert uv == {"accepted": 308, "seconds": 9, "at": (t0 + timedelta(seconds=9)).isoformat()}
    assert ifc.speed(t0.isoformat(), 308, now=t0 + timedelta(seconds=45)) is None
    assert ifc.speed(t0.isoformat(), 40, now=t0 + timedelta(seconds=3)) is None
    line = ifc.unreviewed_line(uv, "ar")
    assert "308" in line and "بدون مراجعة" in line
    ini = {"charter_json": {"inventory_unreviewed": uv, "review": {"focus": {
        "items": [{"n": 1, "file": "src/old.ts", "repo": "a", "repo_title": "Shop Main App"}],
        "decisions": {"1": {"use": "avoid"}}}}}}
    blk = ifc.prompt_block(ini)
    assert "UNREVIEWED INVENTORY: 308" in blk and "src/old.ts: AVOID" in blk
    plan = {"features": [{"milestones": [{"specs": [{"title": "Fix old", "brief": "edit",
                                                     "files": ["src/old.ts"]}]}]}]}
    assert ifc.plan_problems(plan, ifc.decided(ini))


def test_corrections_finish_defaults_undecided_focus_instead_of_refusing(monkeypatch):
    from initiatives import corrections
    monkeypatch.setattr(corrections, "is_accountable", lambda *a: True)
    monkeypatch.setattr(store, "get", lambda t, i: {"id": i, "status": "kickoff",
                                                    "charter_json": {"review": {}}})
    monkeypatch.setattr(corrections, "overlaid_report", lambda t, i: (None, _report()))
    monkeypatch.setattr(corrections, "snapshot", lambda t, i: {"A": "u1"})

    class _Cur:
        def execute(self, *a):
            pass

        def fetchone(self):
            return {}

    class _DB:
        @contextlib.contextmanager
        def get_cursor(self):
            yield _Cur()
    monkeypatch.setattr(corrections, "_db", lambda: _DB())
    monkeypatch.setattr(store, "_require", lambda cur, t, i: {"status": "kickoff"})
    # not in review → the status check refuses, but never 'focus_undecided'
    with pytest.raises(store.StoreError, match="not in inventory review"):
        corrections.finish(tenant_id=T, initiative_id=IID, user_id="u1", threshold=0.5)


# ── 9. plan assumptions ───────────────────────────────────────────────────

NAMES = [r["name"] for r in REPOS]


def test_classify_verifiable_vs_owner():
    v = ac.classify("V1 save-page is POST v1/funnels/{funnelId}/save-page", NAMES)
    assert v["kind"] == "verify" and v["routes"] == ["POST v1/funnels/{funnelId}/save-page"]
    v = ac.classify("Backend V1 already has FunnelBlockComposer and AiFunnelGenerator", NAMES)
    assert v["kind"] == "verify" and v["idents"] == ["FunnelBlockComposer", "AiFunnelGenerator"]
    assert ac.classify("Hosting for FunnelsBack is undecided", NAMES)["kind"] == "owner"
    assert ac.classify("الاختبار المستقل يتم على بيانات أكمي تجريبية", NAMES)["kind"] == "owner"
    assert ac.classify("FunnelsBack is near-empty", NAMES)["empty_repo"]


def test_route_check_and_evaluate():
    eps = ["POST v1/funnels/{funnelId}/steps/{stepId}/save-generated-page", "GET v1/funnels/{id}"]
    assert not ac.route_served("POST v1/funnels/{funnelId}/save-page", eps)
    assert ac.route_served("GET v1/funnels/{x}", eps)
    assert not ac.route_served("DELETE v1/funnels/{x}", eps)
    cls = ac.classify("V1 save-page is POST v1/funnels/{funnelId}/save-page")
    res = ac.evaluate(cls, {"routes": {"POST v1/funnels/{funnelId}/save-page": False}})
    assert res["status"] == "fail" and "NOT served" in res["evidence"][0]
    neg = ac.classify("FunnelsBack has no DbContext")
    assert ac.evaluate(neg, {"idents": {"DbContext": []}})["status"] == "pass"


def test_assumptions_are_pending_never_approved_in_bulk():
    plan = {"assumptions": [{"text": "V1 already has FunnelBlockComposer", "impacts": [2]},
                            {"text": "Hosting is undecided", "impacts": []}]}
    rows = ac.rows_for_plan(plan, [11, 12, 13], NAMES)
    assert [r[3] for r in rows] == ["pending — checked automatically before goal 2",
                                    "pending — the decision-maker is asked before goal 1"]
    assert rows[0][2]["acheck"]["milestone_ids"] == [12] and rows[1][1]["milestone_ids"] == [11]
    assert all("approved" not in r[3] for r in rows)
    from initiatives import plan as pl
    txt = pl.render({"features": [], "assumptions": plan["assumptions"]}, "ar")
    assert "ما بتنعتمد مع الخطة" in txt and "🔎 V1 already has" in txt and "❓ Hosting" in txt


def _arows(*specs):
    return [{"id": 500 + i, "title": t, "raci_snapshot": {"acheck": {
        "kind": ac.classify(t)["kind"], "state": "pending", "milestone_ids": [12],
        "check": ac.classify(t)}}} for i, t in enumerate(specs)]


def _pre_env(monkeypatch, rows, found):
    from initiatives import approvals
    a = Asks()
    sets = []
    monkeypatch.setattr(approvals, "ask_open_question", a.ask)
    monkeypatch.setattr(ac, "pending_rows", lambda t, i, pid: [r for r in rows if not any(
        s[0] == r["id"] and s[1]["state"] in ("verified", "answered") for s in sets)])
    monkeypatch.setattr(ac, "find", lambda t, cls, hint: found)
    monkeypatch.setattr(ac, "_mentioned", lambda t, text: [])
    monkeypatch.setattr(ac, "_set", lambda t, did, acx, outcome: sets.append((did, dict(acx),
                                                                               outcome)))
    return a, sets


INI2 = {"id": IID, "name": "Shop Funnels", "charter_json": {"kickoff": {"lang": "ar"}}}


def test_precheck_pass_goes_fail_asks_one_card_with_evidence(monkeypatch):
    rows = _arows("V1 already has FunnelBlockComposer")
    a, sets = _pre_env(monkeypatch, rows, {"idents": {"FunnelBlockComposer": ["Svc/FBC.cs"]}})
    out = _run(ac.precheck(T, INI2, {"id": 12}, {"id": 70, "title": "Generate page"}))
    assert out == {} and sets[0][1]["state"] == "verified" and a.calls == []
    rows = _arows("V1 save-page is POST v1/funnels/{funnelId}/save-page",
                  "Hosting is undecided")
    a, sets = _pre_env(monkeypatch, rows, {"routes": {
        "POST v1/funnels/{funnelId}/save-page": False}})
    out = _run(ac.precheck(T, INI2, {"id": 12}, {"id": 70, "title": "Generate page"}))
    assert out["hold"] and out["assumption"] == 500 and len(a.calls) == 1   # ONE at a time
    q = a.calls[0]
    assert q["subject_kind"] == "assumption" and q["subject_key"] == "500"
    assert "الخطة افترضت شي الكود بيقول إنو مش هيك" in q["question_ar"]
    assert "NOT served" in q["question_ar"]


def test_precheck_owner_question_and_other_milestones_untouched(monkeypatch):
    rows = _arows("Hosting is undecided")
    a, _ = _pre_env(monkeypatch, rows, {})
    out = _run(ac.precheck(T, INI2, {"id": 12}, {"id": 71, "title": "Deploy"}))
    assert out["hold"] and "في افتراض بالخطة بدّه جوابك قبل «Deploy»" in a.calls[0]["question_ar"]


def test_prepare_holds_the_step_on_an_assumption(monkeypatch):
    from initiatives import execution, reuse

    async def no_reuse(*a, **k):
        return {}

    async def hold(*a, **k):
        return {"hold": True, "assumption": 500}
    monkeypatch.setattr(reuse, "precheck", no_reuse)
    monkeypatch.setattr(ac, "precheck", hold)
    out = _run(execution.prepare(T, INI2, {"id": 12}, {"id": 70, "title": "x", "brief": "b"}))
    assert out["held"] and out["assumption"] == 500


def test_answer_question_dispatches_assumption(monkeypatch):
    got = {}
    monkeypatch.setattr(ac, "on_answer", lambda **kw: got.update(kw) or {"assumption": 500})
    dec = {"id": 600, "status": "proposed", "source": "question:squad",
           "subject_kind": "assumption", "subject_key": "500", "raci_snapshot": {"A": "u1"}}
    db = FakeDB([("FROM decision_log", dec)])
    monkeypatch.setattr(store, "_db", lambda: db)
    from initiatives import escalation, question_queue
    monkeypatch.setattr(escalation, "cancel_for_decision", lambda *a, **k: None)
    monkeypatch.setattr(question_queue, "schedule_advance", lambda *a: None)
    out = store.answer_question(tenant_id=T, initiative_id=IID, decision_id=600, user_id="u1",
                                answer="hosting = AWS EB")
    assert out["assumption"] == 500 and got["answer"] == "hosting = AWS EB"
