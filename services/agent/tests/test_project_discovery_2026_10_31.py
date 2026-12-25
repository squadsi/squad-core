"""test_project_discovery_2026_10_31 — the Discovery stage of a project.

Owner (Alex, 2026-10-31): a big / ambiguous project gets a Discovery stage
(intent cards → competitor research with sources → what already exists at
product level → a phased Product Brief approved on a card) BEFORE architecture
and plan; the plan covers phase 1 only and cites the brief's acceptance
criteria; small tasks skip it. Synthetic fixtures only — no customer data.
"""
from __future__ import annotations

import asyncio
import xml.etree.ElementTree as ET

import pytest

from initiatives import discovery as D
from initiatives import discovery_flow as F
from initiatives import discovery_research as R

T, IID = "tenant_disc_test", "ini_disc1"


def _run(coro):
    return asyncio.run(coro)


def good_brief(**over) -> dict:
    b = {
        "title": "Booking for the demo app",
        "problem": "Visitors can't book a demo slot without emailing us.",
        "target_users": ["prospects", "sales team"],
        "jobs": ["book a 30-minute demo"],
        "recommended_scope": ["public booking page", "availability rules"],
        "non_goals": ["payments", "team round-robin"],
        "risks": ["calendar sync limits"],
        "decisions": [{"question": "Where does it live?", "options": ["extend the web app",
                                                                       "a new module"],
                       "recommended": 0, "why": "the app already has auth"}],
        "phases": [
            {"n": 1, "name": "MVP", "goal": "book a slot", "scope": ["booking page"],
             "acceptance": [{"text": "a visitor books a free slot in under 1 minute",
                             "measure": "< 60 s"},
                            {"text": "the owner sees the booking in the dashboard within 5 s"}]},
            {"n": 2, "name": "v2", "goal": "reminders", "scope": ["email reminders"],
             "acceptance": [{"text": "a reminder is sent 24 h before", "measure": "24 h"},
                            {"text": "3 reminders max per booking"}]},
        ],
        "screens": [{"name": "Book a demo", "purpose": "pick a slot",
                     "blocks": ["header: logo", "calendar: month view", "button: Book"]}],
    }
    b.update(over)
    return D.normalize_brief(b)


# ── classifier ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("text", [
    "Booking system like Calendly for our internal demo repo",
    "I want funnels like ClickFunnels / GoHighLevel for academies",
    "بدي نظام فانلز متل ClickFunnels للأكمي",
    "A complete LMS platform for our students, everything from scratch",
])
def test_classifier_big_projects_run(text):
    c = D.classify([text])
    assert c["run"] is True, c


@pytest.mark.parametrize("text", [
    "Fix the login button color on the settings page",
    "صلّح الخطأ بزر تسجيل الدخول",
    "Rename the 'Reports' label to 'Analytics' in the sidebar menu of the admin app, keep 3 items",
])
def test_classifier_small_tasks_skip(text):
    assert D.classify([text])["run"] is False


def test_classifier_as_is_not_like():
    c = D.classify(["افحصها بالراوتر متل ما اقترحت، والرابط الصح /privacy"])
    assert "competitor_reference" not in c["reasons"]
    assert "competitor_reference" in D.classify(["بدي شي متل Calendly"])["reasons"]


def test_classifier_quick_flag_and_skip_words():
    assert D.classify(["booking like Calendly --quick"]) == {
        **D.classify(["booking like Calendly --quick"]), "run": False, "quick": True}
    assert D.classify(["funnels like ClickFunnels, تخطّى الاستكشاف"])["quick"] is True
    assert D.strip_quick("Add CSV export --quick") == ("Add CSV export", True)
    assert D.strip_quick("Add CSV export") == ("Add CSV export", False)


def test_classifier_signals_multi_repo_and_new_build():
    c = D.classify(["Add an audit trail to orders with 3 event types"], repos=2, kind="new")
    assert "multi_repo" in c["reasons"] and "new_build" in c["reasons"]


def test_named_products():
    assert "calendly" in D.named_products("something like Calendly or cal.com")
    assert "cal.com" in D.named_products("something like Calendly or cal.com")


def test_parse_new_strips_quick():
    from commands.handlers.project import parse_new
    p = parse_new("Reports: add CSV export --quick")
    assert p["quick"] is True and "--quick" not in p["name"] + p["goal"]
    assert not parse_new("Reports: add CSV export").get("quick")


def test_route_shadow_never_runs(monkeypatch):
    monkeypatch.setattr(D, "mode", lambda t: "shadow")
    ini = {"id": IID, "name": "Booking like Calendly", "goal": "booking system like Calendly",
           "kind": "continuation", "charter_json": {}}
    import initiatives.store as S
    monkeypatch.setattr(S, "initiative_repos", lambda *a, **k: [])
    out = F.route(T, ini)
    assert out["run"] is False and out["classification"]["run"] is True


def test_route_on_runs_and_quick_skips(monkeypatch):
    monkeypatch.setattr(D, "mode", lambda t: "on")
    import initiatives.store as S
    monkeypatch.setattr(S, "initiative_repos", lambda *a, **k: [])
    ini = {"id": IID, "name": "Booking", "goal": "booking system like Calendly",
           "kind": "continuation", "charter_json": {}}
    assert F.route(T, ini)["run"] is True
    ini["charter_json"] = {"discovery": {"quick": True, "stage": "skipped"}}
    assert F.route(T, ini)["run"] is False
    small = {"id": IID, "name": "Fix", "goal": "fix the login button color", "kind": "continuation",
             "charter_json": {}}
    assert F.route(T, small)["run"] is False


# ── brief schema ────────────────────────────────────────────────────────

def test_brief_schema_valid_and_ids():
    b = good_brief()
    assert D.validate_brief(b) == []
    assert D.acceptance_ids(b, 1) == ["P1-AC1", "P1-AC2"]
    assert D.acceptance_ids(b, 2) == ["P2-AC1", "P2-AC2"]
    assert b["decisions"][0]["key"] == "d1" and b["decisions"][0]["recommended"] == 0


def test_brief_schema_rejects_unmeasurable_and_missing_parts():
    b = good_brief(non_goals=[], screens=[])
    b["phases"][0]["acceptance"][1] = {"id": "P1-AC2", "text": "it feels nice", "measure": ""}
    errs = D.validate_brief(b)
    assert any("not measurable" in e for e in errs)
    assert any("non-goals" in e for e in errs)
    assert any("screens" in e for e in errs)
    assert D.validate_brief(D.normalize_brief({})) != []


def test_normalize_brief_tolerates_garbage():
    b = D.normalize_brief({"phases": ["x", {"n": "two", "acceptance": ["ok 5"]}],
                           "decisions": [{"question": "Q?", "options": ["a"], "recommended": 9}]})
    assert b["phases"][0]["n"] == 2 and b["phases"][0]["acceptance"][0]["id"] == "P2-AC1"
    assert b["decisions"][0]["recommended"] == 0


# ── gap / plan binding / gating ─────────────────────────────────────────

def test_gap_and_counts():
    matrix = [{"feature": "Booking page", "competitors": {"Calendly": "yes"}},
              {"feature": "Reminders", "competitors": {"Calendly": "yes"}},
              {"feature": "Payments", "competitors": {"Calendly": "partial"}}]
    inv = [{"feature": "Booking page", "status": "works", "repos": [{"name": "demo-web"}],
            "evidence": ["demo-web/src/booking.tsx"]},
           {"feature": "Reminders", "status": "partial", "repos": []}]
    g = D.gap(matrix, inv)
    assert [x["status"] for x in g] == ["works", "partial", "missing"]
    assert D.gap_counts(g) == {"works": 1, "partial": 1, "missing": 1}


def _ini_approved(phase=1) -> dict:
    b = good_brief()
    return {"id": IID, "status": "planning", "charter_json": {"discovery": {
        "required": True, "stage": "approved", "approved_version": 2, "phase": phase,
        "briefs": [{"version": 1, "brief": good_brief(problem="old")},
                   {"version": 2, "brief": b, "status": "approved"}]}}}


def test_plan_block_phase_only_and_criteria():
    blk = D.plan_block(_ini_approved())
    assert "Plan ONLY phase 1" in blk and "[P1-AC1]" in blk and "[P1-AC2]" in blk
    assert "NOT in this phase" in blk and "email reminders" in blk
    assert "payments" in blk           # non-goals carried
    blk2 = D.plan_block(_ini_approved(phase=2))
    assert "Plan ONLY phase 2" in blk2 and "[P2-AC1]" in blk2
    assert D.plan_block({"charter_json": {}}) == ""


def test_plan_problems_require_citations():
    plan = {"features": [{"milestones": [{"outcome": "book", "acceptance": [
        "a visitor books a free slot in under 1 minute [P1-AC1]"]}]}]}
    errs = D.plan_problems(plan, ["P1-AC1", "P1-AC2"])
    assert errs and "P1-AC2" in errs[0]
    plan["features"][0]["milestones"][0]["acceptance"].append("dashboard shows it [P1-AC2]")
    assert D.plan_problems(plan, ["P1-AC1", "P1-AC2"]) == []
    assert D.plan_problems(plan, []) == []


def test_gates_validate_uses_brief_checks():
    from initiatives import gates
    plan = {"features": [{"title": "F", "milestones": [{"title": "M", "outcome": "o",
                                                         "acceptance": ["x"], "specs": []}]}]}
    v = gates._validate(plan, {}, {"brief": ["P1-AC1"]})
    assert v["ok"] is False and any("P1-AC1" in e for e in v["errors"])


def test_blocks_plan():
    assert D.blocks_plan({"status": "discovery", "charter_json": {}}) is True
    assert D.blocks_plan({"status": "planning", "charter_json": {"discovery": {
        "required": True, "stage": "review"}}}) is True
    assert D.blocks_plan(_ini_approved()) is False
    assert D.blocks_plan({"status": "planning", "charter_json": {"discovery": {
        "required": True, "stage": "skipped"}}}) is False
    assert D.blocks_plan({"status": "planning", "charter_json": {}}) is False


def test_draft_plan_refuses_while_discovery_open(monkeypatch):
    from initiatives import flag, gates, store
    monkeypatch.setattr(flag, "is_active", lambda t: True)
    monkeypatch.setattr(store, "get", lambda t, i: {"id": i, "status": "planning", "charter_json": {
        "discovery": {"required": True, "stage": "research"}}})
    out = _run(gates.draft_plan(T, IID, send=False))
    assert out == {"ok": False, "reason": "discovery_open"}


def test_approve_plan_refused_while_brief_open(monkeypatch):
    from initiatives import gates, store
    monkeypatch.setattr(gates, "pending_gate", lambda t, i: {"id": 5, "decision_type": "plan_approval"})
    monkeypatch.setattr(store, "get", lambda t, i: {"id": i, "status": "planning", "charter_json": {
        "discovery": {"required": True, "stage": "review"}}})
    with pytest.raises(store.StoreError, match="brief_open"):
        _run(gates.approve(T, {"id": IID}, {"id": "u1"}))


def test_gate_guard_sql_and_pr_hold(monkeypatch):
    from initiatives import gate_guard as G
    assert "gi.status = 'discovery'" in G.CLAIM_BLOCKED_SQL
    assert G.CLAIM_BLOCKED_SQL.startswith("EXISTS (SELECT 1 FROM epics ge JOIN decision_log gd")
    assert G.CLAIM_BLOCKED_SQL.count("(") == G.CLAIM_BLOCKED_SQL.count(")")
    from initiatives import halt, step_bounds
    monkeypatch.setattr(G, "epic_spec_of_session", lambda s: (7, 70))
    monkeypatch.setattr(step_bounds, "pr_hold", lambda es, p: "")
    monkeypatch.setattr(halt, "epic_halted", lambda e: "")
    monkeypatch.setattr(G, "blocking_for_epic", lambda e, *_a: [])
    monkeypatch.setattr(G, "discovery_open", lambda e: True)
    assert G.pr_hold({"phone": "epic:7:70"}).startswith(G.HELD_PREFIX)
    monkeypatch.setattr(G, "discovery_open", lambda e: False)
    assert G.pr_hold({"phone": "epic:7:70"}) == ""


def test_gate_guard_discovery_open_db_error_defers_to_decision_check(monkeypatch):
    from initiatives import gate_guard as G

    class Boom:
        def fetch_one(self, *a, **k):
            raise RuntimeError("db down")

        def fetch_all(self, *a, **k):
            raise RuntimeError("db down")
    monkeypatch.setattr(G, "_db", lambda: Boom())
    assert G.discovery_open(3) is False   # the decision check (asked first) holds on a DB error


# ── cost guard ──────────────────────────────────────────────────────────

def test_cost_cap_and_note(monkeypatch):
    monkeypatch.setenv("SQ_DISCOVERY_BUDGET_CENTS", "100")
    assert D.budget_cents() == 100
    assert D.over_budget(999_999) is False and D.over_budget(1_000_000) is True
    assert D.over_budget(10**9, cap_cents=0) is False      # 0 = no cap
    st = D.note_cost({}, "research", 1000, 6000)
    st = D.note_cost(st, "research", 6000, 7000)
    assert st["cost"]["by_stage"]["research"] == 6000 and st["cost"]["total_micros"] == 7000
    assert D.usd(1_234_567) == "$1.23"


class Hit:
    def __init__(self, url, title="", description=""):
        self.url, self.title, self.description = url, title, description


class SRes:
    def __init__(self, hits, ok=True):
        self.ok, self.hits, self.error = ok, hits, ""


class FRes:
    def __init__(self, url, text):
        self.ok, self.text, self.final_url, self.title, self.error = bool(text), text, url, "t", ""


def _fake_llm(system, prompt):
    if system.startswith("You pick competitor"):
        return {"competitors": [{"name": "Cal.com", "url": "https://cal.com"},
                                {"name": "Acuity", "url": "https://acuityscheduling.com"}]}
    if system.startswith("You are Squad's product analyst comparing"):
        return {"features": [
            {"feature": "Booking page", "term": "booking",
             "competitors": {"Calendly": "yes", "Cal.com": "yes", "Acuity": "yes"},
             "sources": ["S1", "S2"]},
            {"feature": "Payments", "term": "payment",
             "competitors": {"Calendly": "yes", "Cal.com": "partial"}, "sources": []}]}
    if system.startswith("You are Squad's product analyst"):
        return {"users": ["prospects"], "job": "", "must_haves": [], "references": [],
                "product_area": "appointment booking"}
    return {}


def test_research_with_sources_and_budget():
    queries = []

    async def search(q):
        queries.append(q)
        if "alternatives" in q:
            return SRes([Hit("https://cal.com", "Cal.com"), Hit("https://blog.x/top10")])
        name = q.split(" features")[0].lower().replace(".", "")
        return SRes([Hit(f"https://{name}.com/features", name)])

    async def fetch(url):
        return FRes(url, f"features of {url}: booking pages, calendars")

    intent = {"product_area": "appointment booking", "must_haves": ["Booking page", "Reminders"],
              "references": [{"name": "Calendly", "url": ""}]}
    res = _run(R.research(intent, search=search, fetch=fetch, llm=_fake_llm))
    names = [c["name"] for c in res["competitors"]]
    assert names[:3] == ["Calendly", "Cal.com", "Acuity"]
    assert [c["found"] for c in res["competitors"]] == [False, True, True]
    row = next(r for r in res["matrix"] if r["feature"] == "Booking page")
    assert row["sources"] and all(s.startswith("https://") for s in row["sources"])
    pay = next(r for r in res["matrix"] if r["feature"] == "Payments")
    assert pay["competitors"]["Calendly"] == "unknown"      # a "yes" without a source is dropped
    assert any(r["feature"] == "Reminders" and r.get("must_have") for r in res["matrix"])
    # budget exhausted → no search, no fetch, no LLM
    calls = []
    res2 = _run(R.research(intent, search=search, fetch=fetch,
                           llm=lambda s, p: calls.append(s) or {}, budget_left=lambda: False))
    assert res2["queries"] == [] and res2["fetched"] == [] and calls == []


def test_research_survives_search_errors():
    async def search(q):
        raise RuntimeError("network")

    async def fetch(url):
        raise RuntimeError("network")
    res = _run(R.research({"product_area": "x", "references": [{"name": "A"}]}, search=search,
                          fetch=fetch, llm=lambda s, p: {}))
    assert res["matrix"] == [] or all(r.get("must_have") for r in res["matrix"])
    assert res["errors"]


# ── intent ──────────────────────────────────────────────────────────────

def test_intent_slots_and_answers():
    it = R.normalize_intent({"users": ["owners"], "job": ""}, ["calendly"])
    assert R.missing_slots(it) == ["job", "must_haves"]
    it = R.apply_answer(it, "must_haves", "booking page, reminders، cancel")
    assert it["must_haves"] == ["booking page", "reminders", "cancel"]
    it = R.apply_answer(it, "references", "ولا شي")
    assert it["references"] == [{"name": "-", "url": ""}]
    it = R.apply_answer(it, "references", "ولا شي — شوف إنت شو موجود بالسوق")
    assert it["references"] == [{"name": "-", "url": ""}]
    it = R.apply_answer(it, "references", "no, find them yourself")
    assert it["references"] == [{"name": "-", "url": ""}]
    it = R.apply_answer(it, "references", "Calendly, https://cal.com")
    assert {"name": "cal.com", "url": "https://cal.com"} in it["references"]
    en, ar = R.slot_question("users", "Demo", "ar")
    assert "Demo" not in en and "مين" in ar and ar.startswith("🔎 الاستكشاف")


# ── inventory (product level) ───────────────────────────────────────────

def test_inventory_status_from_code_index():
    repos = [{"project_id": "p1", "name": "demo-web"}, {"project_id": "p2", "name": "demo-api"}]

    def atlas(tenant, pids, term):
        if term == "booking":
            comps = [{"kind": "file", "name": f"b{i}", "file_path": f"src/app/booking/b{i}.component.ts"}
                     for i in range(6)]
            eps = [{"kind": "endpoint", "name": f"GET /booking/{i}", "file_path": "api/booking.py"}
                   for i in range(6)]
            return {"p1": comps, "p2": eps}
        if term == "reminder":
            return {"p2": [{"kind": "file", "name": "x", "file_path": "api/reminder_job.py"}]}
        return {}
    matrix = [{"feature": "Booking page", "term": "booking"}, {"feature": "Reminders", "term": "reminder"},
              {"feature": "Payments", "term": "payment"}]
    inv = R.inventory(T, matrix, repos, atlas=atlas)
    st = {i["feature"]: i["status"] for i in inv}
    assert st == {"Booking page": "works", "Reminders": "partial", "Payments": "missing"}
    assert inv[0]["evidence"] and inv[0]["repos"]


def test_generic_terms_never_prove_a_feature_works():
    full = {"repos": [{"layers": ["ui", "api"], "substantial": True}], "substantial": True}
    assert R.status_of(full, "booking") == "works"
    assert R.status_of(full, "admin") == "partial" and R.status_of(full, "ai") == "partial"
    assert R.status_of({"repos": []}, "admin") == "missing"


# ── the brief draft (repair round) + cards ──────────────────────────────

def test_draft_brief_repairs_once():
    calls = []
    bad = {"problem": "p", "target_users": ["u"], "phases": [{"n": 1, "scope": ["s"],
                                                              "acceptance": ["vague"]}]}

    def llm(system, prompt):
        calls.append(prompt)
        return bad if len(calls) == 1 else {**good_brief()}
    b, errs = _run(R.draft_brief(llm=llm, name="Demo", texts=["booking like Calendly"], intent={},
                                 matrix=[], inv=[], lang="ar"))
    assert len(calls) == 2 and "previous brief had these problems" in calls[1]
    assert errs == [] and b["phases"][0]["n"] == 1
    assert "LANG: ar" in calls[0]


def test_brief_prompt_carries_decisions_and_edit():
    p = R.brief_prompt(name="Demo", texts=["x"], intent={}, matrix=[], inv=[], lang="en",
                       note="drop payments", previous={"problem": "old"},
                       decisions=[{"question": "Where?", "chosen": "a new module"}])
    assert "drop payments" in p and "a new module" in p and "PREVIOUS BRIEF" in p


def test_scrub_ids_keeps_portal_links():
    from initiatives import guide
    iid = "ini_5d8fd08c17"
    txt = f"Project {iid} — https://squad.example.com/projects/{iid}#brief"
    out = guide.scrub_ids(txt, {iid: "Demo"})
    assert out == f"Project Demo — https://squad.example.com/projects/{iid}#brief"


def test_redraft_keeps_the_owner_decisions():
    decided = [{"question": "Where?", "options": ["a", "b"], "recommended": 0, "chosen": "b"}]
    b, _ = _run(R.draft_brief(llm=lambda s, p: good_brief(), name="Demo", texts=["x"], intent={},
                              matrix=[], inv=[], lang="en", decisions=decided))
    assert [(d["question"], d["chosen"]) for d in b["decisions"]] == [("Where?", "b")]


def test_display_name_and_clip():
    assert R.display_name("calendly") == "Calendly" and R.display_name("cal.com") == "cal.com"
    assert R.display_name("HubSpot Meetings") == "HubSpot Meetings"
    assert F.clip("one two three four", 10) == "one two…"
    assert F.clip("short", 10) == "short"


def test_brief_card_arabic_compact():
    entry = {"version": 2, "brief": good_brief(),
             "gap": [{"status": "works"}, {"status": "missing"}, {"status": "missing"}]}
    st = {"research": {"competitors": [{"name": "Calendly"}, {"name": "Cal.com"}],
                       "fetched": [{"url": "https://calendly.com"}]}}
    en, ar = F.brief_card("Demo", st, entry, IID)
    assert "ملخّص المنتج — نسخة 2" in ar and "Calendly · Cal.com" in ar
    assert "✅ 1 شغّال" in ar and "❌ 2 مش موجود" in ar
    assert f"/projects/{IID}#brief" in ar and "المرحلة 1" in ar
    assert "Product Brief v2" in en
    assert len(ar.splitlines()) <= 12


def test_decision_card_and_option_text():
    d = good_brief()["decisions"][0]
    en, ar = F.decision_card_text(d, "Demo", 1, 2)
    assert "1️⃣ extend the web app ⭐" in en and "قرار منتج" in ar and "Demo" not in en
    assert F.option_text(d, "o2") == "a new module"
    assert F.option_text(d, "1") == "extend the web app"
    assert F.option_text(d, "ok") == "extend the web app"
    assert F.option_text(d, "something else entirely") == "something else entirely"


def test_render_full_and_wireframes():
    b = good_brief()
    st = {"briefs": [{"version": 1, "brief": b, "gap": [{"feature": "Booking page",
                                                           "status": "works", "repos": ["web"]}]}],
          "research": {"competitors": [{"name": "Calendly"}],
                       "matrix": [{"feature": "Booking page", "competitors": {"Calendly": "yes"}}]}}
    txt = F.render_full(st, "en")
    assert "[P1-AC1]" in txt and "Calendly" in txt and "Book a demo" in txt
    svg = R.wireframe_svg(b["screens"][0], rtl=True)
    root = ET.fromstring(svg)
    assert root.tag.endswith("svg") and svg.count("<rect") == 2 + 3
    assert "+--" in R.wireframe_ascii(b["screens"][0])


# ── chat cards / buttons ────────────────────────────────────────────────

def test_cards_kinds_for_discovery_rows():
    from chat import cards
    brief = {"source": "discovery:brief", "subject_kind": "discovery", "subject_key": "brief:v1",
             "decision_type": "scope_change"}
    phase = {"source": "discovery:phase", "subject_kind": "discovery", "subject_key": "phase:2",
             "decision_type": "scope_change"}
    dec = {"source": "question:squad", "subject_kind": "discovery", "subject_key": "dec:v1:d1"}
    intent = {"source": "question:squad", "subject_kind": "discovery", "subject_key": "intent:job"}
    assert cards.decision_kind(brief) == "brief"
    assert cards.decision_kind(phase) == "phase_next"
    assert cards.decision_kind(dec) == "brief_choice"
    assert cards.decision_kind(intent) == "question"
    keys = [b.key for b in cards.BUTTONS["brief"]]
    assert keys[:3] == ["approve", "change", "ask"]
    assert cards.localize_label("✅ Approve", "ar") == "✅ اعتمد"
    assert cards.localize_label("✏️ Edit", "ar") == "✏️ عدّل"
    assert cards.localize_label("❓ Question", "ar") == "❓ سؤال"


def test_choice_card_buttons_follow_options():
    from chat import cards
    two = cards.build("brief_choice", "Q\n1️⃣ a ⭐\n2️⃣ b", iid=IID, did=3)
    assert [b.key for b in two.actions] == ["o1", "o2", "change", "ask"]
    assert cards.localize_label("1️⃣ Option 1", "ar") == "1️⃣ الخيار 1"
    three = cards.build("brief_choice", "Q\n1️⃣ a\n2️⃣ b\n3️⃣ c", iid=IID, did=3)
    assert "o3" in [b.key for b in three.actions]


def test_command_for_discovery_kinds():
    from chat import actions
    assert actions.command_for("brief", "approve", IID, 9) == ("approve", IID)
    assert actions.command_for("brief", "change", IID, 9, "drop payments") == (
        "change", f"{IID} drop payments")
    assert actions.command_for("brief_choice", "o2", IID, 9) == ("answer", f"{IID} 9 o2")
    assert actions.command_for("brief_choice", "change", IID, 9, "both") == ("answer", f"{IID} 9 both")
    assert actions.command_for("phase_next", "approve", IID, 9) == ("approve", IID)


# ── the stage tracker / next step ───────────────────────────────────────

def test_guide_discovery_stage():
    from initiatives import guide
    f = guide.Facts(status="discovery", kind="continuation", discovery="research")
    assert guide.current_stage(f) == "discovery"
    st = guide.stages_for(f)
    assert st[:3] == ("kickoff", "sheet", "discovery") and "plan" in st
    line = guide.tracker_full(f, "ar")
    assert "▶ الاستكشاف" in line and "✓ ورقة المشروع" in line
    step = guide.next_step(f, name="Demo", lang="ar")
    assert step.key == "skip_discovery" and "تتخطّاه" in step.text
    f.brief_pending = True
    assert guide.next_step(f, name="Demo", lang="en").key == "brief"
    f.brief_pending, f.disc_questions = False, 2
    assert guide.next_step(f, name="Demo", lang="en").key == "arch"
    skipped = guide.Facts(status="planning", kind="new", discovery="skipped")
    assert "discovery" not in guide.stages_for(skipped)
    done = guide.Facts(status="planning", kind="new", discovery="approved")
    assert guide.stages_for(done)[2] == "discovery" and guide.current_stage(done) == "plan"


# ── flow (in-memory store) ──────────────────────────────────────────────

class Mem:
    def __init__(self, ini):
        self.ini = ini
        self.posted = []

    def load(self, t, i):
        return self.ini, D.state_of(self.ini)

    def save(self, t, i, st):
        self.ini.setdefault("charter_json", {})["discovery"] = dict(st)


@pytest.fixture
def mem(monkeypatch):
    ini = {"id": IID, "name": "Demo booking", "goal": "a booking system like Calendly",
           "status": "discovery", "kind": "continuation", "charter_json": {"discovery": {
               "required": True, "stage": "research", "lang": "ar", "budget_cents": 300,
               "intent": {"product_area": "appointment booking", "must_haves": ["Booking page"],
                          "references": [{"name": "Calendly", "url": ""}], "users": ["prospects"],
                          "job": "book a demo"},
               "cost": {"brave_queries": 0, "by_stage": {}}}}}
    m = Mem(ini)
    monkeypatch.setattr(D, "load", m.load)
    monkeypatch.setattr(D, "save_state", m.save)
    monkeypatch.setattr(D, "llm_micros", lambda t, i: 0)
    monkeypatch.setattr(F, "_repos_for", lambda t, i: [{"project_id": "p1", "name": "demo-web"}])

    async def post(t, ini, st, entry, send=True):
        m.posted.append(entry)
        return {"stage": "review", "version": entry["version"]}
    monkeypatch.setattr(F, "post_brief", post)
    return m


def test_flow_research_to_brief(mem, monkeypatch):
    async def search(q):
        return SRes([Hit("https://calendly.com/features", "Calendly")])

    async def fetch(url):
        return FRes(url, "Calendly: booking pages, reminders, payments")

    def llm(system, prompt):
        if system.startswith("You are Squad's product lead"):
            return good_brief(decisions=[])
        return _fake_llm(system, prompt)
    out = _run(F.run_step(T, IID, "research", llm=llm, search=search, fetch=fetch,
                          atlas=lambda t, p, term: {}, send=False))
    st = D.state_of(mem.ini)
    assert out["stage"] == "review" and mem.posted and mem.posted[0]["version"] == 1
    assert st["research"]["fetched"] and st["inventory"]
    assert st["cost"]["brave_queries"] >= 1 and "research" in st["cost"]["by_stage"]
    assert st["cost"]["total_micros"] == st["cost"]["brave_queries"] * D.brave_micros()


def test_flow_budget_capped_still_writes_brief(mem, monkeypatch):
    monkeypatch.setattr(D, "llm_micros", lambda t, i: 10**9)   # way over the cap
    seen = []

    def llm(system, prompt):
        seen.append(system[:30])
        return good_brief(decisions=[]) if system.startswith("You are Squad's product lead") else {}

    async def search(q):
        raise AssertionError("no search over budget")
    out = _run(F.run_step(T, IID, "research", llm=llm, search=search,
                          fetch=lambda u: None, atlas=lambda *a: {}, send=False))
    st = D.state_of(mem.ini)
    assert out["stage"] == "review" and st["budget_capped"] is True
    assert st["research"]["queries"] == []


def test_flow_not_open_is_noop(mem):
    mem.ini["charter_json"]["discovery"]["stage"] = "skipped"
    assert _run(F.run_step(T, IID, "research", send=False)) == {"skipped": "not_open"}
    mem.ini["charter_json"]["discovery"]["stage"] = "research"
    mem.ini["status"] = "planning"
    assert _run(F.run_step(T, IID, "research", send=False))["skipped"].startswith("status")


def test_on_answer_intent_schedules_research(monkeypatch, mem):
    calls = []
    monkeypatch.setattr(F, "schedule", lambda t, i, step, **k: calls.append(step))
    monkeypatch.setattr(F, "_open_rows", lambda t, i, p: [])
    out = F.on_answer(tenant_id=T, initiative_id=IID, question={"subject_key": "intent:job"},
                      answer="book a 30-min demo", user_id="u1")
    assert out == {"discovery": "intent", "slot": "job"} and calls == ["research"]
    assert D.state_of(mem.ini)["intent"]["job"] == "book a 30-min demo"


def test_on_answer_decision_sets_choice(monkeypatch, mem):
    calls = []
    monkeypatch.setattr(F, "schedule", lambda t, i, step, **k: calls.append((step, k.get("note"))))
    monkeypatch.setattr(F, "_open_rows", lambda t, i, p: [])
    mem.ini["charter_json"]["discovery"]["briefs"] = [{"version": 1, "brief": good_brief()}]
    F.on_answer(tenant_id=T, initiative_id=IID, question={"subject_key": "dec:v1:d1"},
                answer="o2", user_id="u1")
    b = D.current_brief(D.state_of(mem.ini))["brief"]
    assert b["decisions"][0]["chosen"] == "a new module"
    assert calls == [("brief", "__decisions__")]


def test_after_decisions_following_recommendation_posts_same_brief(mem):
    b = good_brief()
    b["decisions"][0]["chosen"] = "extend the web app"
    mem.ini["charter_json"]["discovery"].update(stage="decisions", briefs=[{"version": 1, "brief": b}])
    out = _run(F.run_step(T, IID, "brief", note="__decisions__", llm=lambda s, p: {},
                          send=False))
    assert out["version"] == 1 and mem.posted[-1]["version"] == 1


def test_skip_requires_control(monkeypatch):
    from initiatives import control, store
    monkeypatch.setattr(control, "may_control", lambda *a: False)
    with pytest.raises(store.StoreError):
        _run(F.skip(T, {"id": IID, "charter_json": {}}, {"id": "u2"}))


def test_skip_moves_on(monkeypatch, mem):
    from initiatives import control
    monkeypatch.setattr(control, "may_control", lambda *a: True)

    class DB:
        def __init__(self):
            self.sql = []

        def execute(self, q, a=None):
            self.sql.append(q)
    db = DB()
    monkeypatch.setattr(D, "_db", lambda: db)
    went = []
    monkeypatch.setattr(F, "continue_deferred", lambda t, i, u: went.append(u) or "inventory")
    msg = _run(F.skip(T, mem.ini, {"id": "u1"}, lang="ar"))
    assert "انتخطّى الاستكشاف" in msg and went == ["u1"]
    assert D.state_of(mem.ini)["stage"] == "skipped"
    assert any("superseded" in q for q in db.sql)


# ── end-of-phase demo ───────────────────────────────────────────────────

def test_demo_text_criteria_check():
    st = _ini_approved()["charter_json"]["discovery"]
    ms = [{"id": 1, "status": "complete", "outcome": "book a slot",
           "acceptance": ["books in under 1 min [P1-AC1]", "dashboard [P1-AC2]"]}]
    runs = {1: {"pages": [{"shot_url": "https://x/shot1"}],
                "criteria": [{"criterion": "books in under 1 min [P1-AC1]", "verdict": "pass"}]}}
    txt = F.demo_text("Demo", st, ms, runs, "ar")
    assert "عرض المرحلة 1" in txt and "https://x/shot1" in txt
    assert "✅ [P1-AC1]" in txt and "🟡 [P1-AC2]" in txt and "المرحلة الجاية 2" in txt


# ── misc ────────────────────────────────────────────────────────────────

def test_plan_card_repo_names_not_ids():
    from initiatives import gates
    plan = {"features": [{"milestones": [{"specs": [{"repo": "proj_abc123"}, {"repo": "web"}]}]}]}
    gates.name_repos(plan, {"proj_abc123": "Demo Web"})
    assert [s["repo"] for s in plan["features"][0]["milestones"][0]["specs"]] == ["Demo Web", "web"]


def test_migration_108_reversible_shape():
    import importlib.util
    import pathlib
    p = pathlib.Path(__file__).resolve().parents[1] / "alembic" / "versions" / "108_project_discovery.py"
    spec = importlib.util.spec_from_file_location("m108", p)
    m = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(m)
    except ModuleNotFoundError:
        pytest.skip("alembic not installed")
    assert "discovery" in m.STATUSES and "discovery" not in m.OLD_STATUSES
    assert m.down_revision == "107" and "WHERE status = 'discovery'" in m.DOWN_MOVE
    assert callable(m.upgrade) and callable(m.downgrade)
