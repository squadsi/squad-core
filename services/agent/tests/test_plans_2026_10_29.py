"""Phase 3 "nothing disappears silently" (2026-10-29, Acme Funnels forensics §1.3/§5.2):
plan diff card (initiatives/plan_diff.py), one plan at a time (plan_guard.py), binding decisions
as constraints everywhere (constraints.py)."""
import asyncio

import pytest

from initiatives import constraints as cs
from initiatives import plan_diff as pd
from initiatives import plan_guard as pg

GOAL = "يقدر صاحب الأكاديمية يبني قمعات بيعية، ويستخدم Magic Block والـ AI Service"
REPOS = ["Acme Backend V1", "Acme Main App", "Acme AI Project", "FunnelsBack",
         "Funnels Front"]


def _plan(*ms):
    return {"features": [{"title": "F", "milestones": [
        {"title": t, "outcome": o, "acceptance": list(a), "specs": list(s)} for t, o, a, s in ms]}]}


APPROVED = _plan(
    ("أول قمع لصاحب الأكاديمية", "تشوف قائمة قمعاتك وتنشئ قمع جديد",
     ["تشوف قائمة القمعات"], []),
    ("نظام تصميم مطابق للمنتج", "صفحات القمعات تبدو مثل صفحات تطبيقك الرئيسي: نفس الألوان والخطوط",
     ["الأزرار بنفس الشكل"], []),
    ("تعديل ومعاينة ونشر القمع", "تعدل صفحات قمعك، تعاينها كما يراها الزائر، وتنشرها بزر واحد.",
     ["تنشر القمع وتفتح رابطه العام"], []))
DRAFT = _plan(("القمعات تتعدل وتتحذف من الواجهة", "تقدر تعدل اسم القمع أو تحذفه",
               ["تحذف قمع ويختفي من القائمة", "تغير اسم قمع وتشوف التغيير"], []))
NEW = _plan(("أساس آمن", "تسجّل دخول وتشوف قائمة قمعات أكاديميتك فقط",
             ["لما تفتح أكاديمية ثانية ما تقدر تعدل القمعة"], []),
            ("إنشاء قمعة وتوليد صفحتها", "تنشئ قمعة جديدة وتولّد صفحتها الأولى", [], []))
BASE = [{"id": 165, "kind": "approved", "plan": APPROVED, "at": "", "reason": ""},
        {"id": 196, "kind": "withdrawn", "plan": DRAFT, "at": "",
         "reason": "drafted before the architecture answers"}]


# ── plan_diff: capabilities ───────────────────────────────────────────────

def test_caps_object_and_negation_and_prepositions():
    v = pd.object_vocab([GOAL])
    assert "delete:قمع" in pd.caps_of("تحذف قمع ويختفي من القائمة", v)
    assert "edit:قمع" in pd.caps_of("تغير اسم قمع وتشوف التغيير", v)          # attribute skipped
    assert "delete:قمع" not in pd.caps_of("حذف قاعدة القمعات الخاصة من FunnelsBack", v)
    assert "edit:قمع" not in pd.caps_of("أكاديمية ثانية ما تقدر تفتح أو تعدل القمعة", v)
    assert "generate:page" in pd.caps_of("تنشئ قمعة وتولّد صفحتها الأولى", v)  # «و» prefix
    assert "generate:قمع" not in pd.caps_of("فتظهر الصفحة المولدة في القمع", v)
    assert "design" in pd.caps_of("نظام التصميم يُنسخ من Main App", v)
    assert {"publish", "preview"} <= set(pd.caps_of("تعديل ومعاينة ونشر القمع", v))
    assert pd.tokens("بيعية، ويستخدم") == ["بيعية", "ويستخدم"]   # «،» is punctuation


def test_diff_lists_dropped_with_sources_and_skips_decided():
    sheet = {"scope_in": ["أخذ نظام التصميم من Main App وBackend V1 بشكل منسوخ"]}
    d = pd.diff(NEW, BASE, charter=sheet, vocab_texts=[GOAL])
    caps = [e["cap"] for e in d["dropped"]]
    assert caps[:3] == ["design", "preview", "publish"] or {"design", "publish", "preview"} <= set(caps)
    assert {"delete:قمع", "edit:قمع"} <= set(caps)
    design = next(e for e in d["dropped"] if e["cap"] == "design")
    assert {s["kind"] for s in design["sources"]} == {"approved", "sheet"}
    assert next(e for e in d["dropped"] if e["cap"] == "delete:قمع")["sources"][0]["kind"] == \
        "withdrawn"
    assert [e["n"] for e in d["dropped"]] == list(range(1, len(caps) + 1))
    assert d["withdrawn"][0]["id"] == 196
    d2 = pd.diff(NEW, BASE, charter=sheet, vocab_texts=[GOAL], decided=["design"])
    assert "design" not in [e["cap"] for e in d2["dropped"]]


def test_card_arabic_numbered_with_recommendation_and_withdrawals():
    d = pd.diff(NEW, BASE, vocab_texts=[GOAL])
    c = pd.card(d, "ar", name="Acme Funnels")
    assert c["text"].startswith("🧾 مشروع «Acme Funnels»: هاي الشغلات طارت")
    assert "1. 🎨 نظام التصميم" in c["text"] and "💡 ✅ موافق = كلهم بيطيروا" in c["text"]
    assert "↩️ قبل هالخطة انسحبت مسودة وحدة — السبب: انكتبت قبل أجوبتك" in c["text"]
    assert "Project" not in c["text"]          # no English on an Arabic card
    assert "🧾 Project 'X': the new plan DROPS" in pd.card(d, "en", name="X")["text"]


@pytest.mark.parametrize("answer,keep,drop,undecided", [
    ("موافق", [], [1, 2, 3, 4], []),
    ("ok", [], [1, 2, 3, 4], []),
    ("رجّع 1 و3 والباقي احذفه", [1, 3], [2, 4], []),
    ("رجّع ١، ٣ والباقي احذفه", [1, 3], [2, 4], []),
    ("keep 2", [2], [], [1, 3, 4]),
    ("drop 1, 2 and keep the rest", [3, 4], [1, 2], []),
    ("احذف الكل", [], [1, 2, 3, 4], []),
    ("رجّع الكل", [1, 2, 3, 4], [], []),
])
def test_parse_answer(answer, keep, drop, undecided):
    assert pd.parse_answer(answer, [1, 2, 3, 4]) == {"keep": keep, "drop": drop,
                                                    "undecided": undecided}


def test_keep_problems_and_redraft_note():
    keep = {"design": {"label": "🎨 design system", "where": "the approved plan"}}
    assert pd.keep_problems(NEW, keep, [GOAL])
    assert not pd.keep_problems(APPROVED, keep, [GOAL])
    assert "KEEP" in pd.redraft_note(list(keep.values()))


def test_baseline_from_last_approved_or_shown():
    rows = [{"id": 158, "status": "superseded", "outcome": "withdrawn by system: x",
             "raci_snapshot": {"asked": {"sent": True}}, "body_json": {"plan": DRAFT}},
            {"id": 165, "status": "superseded", "decided_by": "u", "decided_at": "t",
             "raci_snapshot": {}, "body_json": {"plan": APPROVED}},
            {"id": 193, "status": "superseded", "outcome": "withdrawn by system: drafted before "
             "the architecture answers", "raci_snapshot": {}, "body_json": {"plan": DRAFT}}]
    b = pd.baseline_from(rows, 199)
    assert [(x["id"], x["kind"]) for x in b] == [(165, "approved"), (193, "withdrawn")]
    assert b[1]["reason"].startswith("drafted before")


def test_approval_refused_while_drops_undecided(monkeypatch):
    from initiatives import store
    ini = {"id": "i1", "goal": GOAL, "charter_json": {"plan_diff": {"pending": {
        "plan": 7, "items": [{"n": 1, "cap": "design", "label": "design"}]}}}}
    monkeypatch.setattr(store, "get", lambda t, i: ini)
    monkeypatch.setattr(pd, "open_for", lambda t, i: [])
    assert pd.approval_problems("t", "i1", 7, NEW) == ["plan_drops_open"]
    ini["charter_json"]["plan_diff"]["dropped"] = {"design": {"label": "design"}}
    assert pd.approval_problems("t", "i1", 7, NEW) == []


def test_on_answer_records_keep_and_drop(monkeypatch):
    from initiatives import store
    ini = {"id": "i1", "charter_json": {"plan_diff": {"pending": {"plan": 7, "items": [
        {"n": 1, "cap": "design", "label": "d"}, {"n": 2, "cap": "publish", "label": "p"}]}}}}
    saved = {}
    monkeypatch.setattr(store, "get", lambda t, i: ini)
    monkeypatch.setattr(pd, "_save_state", lambda t, i, st: saved.update(st))
    out = pd.on_answer("t", {"id": 9, "initiative_id": "i1"}, "رجّع 1 والباقي احذفه", "u1")
    assert out["plandiff"] == {"keep": [1], "drop": [2], "undecided": []}
    assert set(saved["keep"]) == {"design"} and set(saved["dropped"]) == {"publish"}


def test_follow_up_presents_plan_after_drop_all(monkeypatch):
    from initiatives import gates, plan_store, question_queue, store
    ini = {"id": "i1", "charter_json": {"plan_diff": {
        "pending": {"plan": 7, "items": [{"n": 1, "cap": "design", "label": "d"}]},
        "dropped": {"design": {"label": "d", "plan": 7}}}}}
    monkeypatch.setattr(store, "get", lambda t, i: ini)
    monkeypatch.setattr(pd, "open_for", lambda t, i: [])
    monkeypatch.setattr(question_queue, "open_rows", lambda t, i: [])
    monkeypatch.setattr(plan_store, "pending", lambda t, i, ty: {"id": 7})
    sent = []

    async def present(t, i, d):
        sent.append(d)
    monkeypatch.setattr(gates, "present_plan", present)
    asyncio.run(pd.follow_up("t", "i1", "u1"))
    assert sent == [7]


def test_follow_up_redrafts_when_owner_keeps(monkeypatch):
    from initiatives import gates, plan_store, question_queue, store
    ini = {"id": "i1", "charter_json": {"plan_diff": {
        "pending": {"plan": 7, "items": [{"n": 1, "cap": "design", "label": "d"}]},
        "keep": {"design": {"label": "d", "plan": 7, "where": "approved"}}}}}
    monkeypatch.setattr(store, "get", lambda t, i: ini)
    monkeypatch.setattr(pd, "open_for", lambda t, i: [])
    monkeypatch.setattr(question_queue, "open_rows", lambda t, i: [])
    monkeypatch.setattr(plan_store, "pending", lambda t, i, ty: {"id": 7})
    calls = []

    async def wd(t, i, d, reason, lang=""):
        calls.append(("withdraw", d, reason))
    monkeypatch.setattr(gates, "withdraw_plan", wd)
    monkeypatch.setattr(gates, "schedule_plan", lambda *a, **k: calls.append(("plan", k["key"],
                                                                             k["trigger"])))
    asyncio.run(pd.follow_up("t", "i1", "u1"))
    assert calls == [("withdraw", 7, "kept dropped items"), ("plan", "keep:7", "owner")]


def test_reason_texts_shown_never_silent():
    lines = pd.withdrawn_lines([{"reason": "replaced by a newer draft"},
                                {"reason": "drafted before the architecture answers"}], "ar")
    assert "مسودتين" in lines[0] and "إجت مسودة أحدث" in lines[0]


# ── plan_guard ─────────────────────────────────────────────────────────────

def test_trigger_of():
    assert pg.trigger_of("change:12") == "owner"
    assert pg.trigger_of("keep:7") == "owner"
    assert pg.trigger_of("arch:193") == "answers"
    assert pg.trigger_of("resume:181") == "auto"
    assert pg.trigger_of("abc123", "owner") == "owner"


@pytest.mark.parametrize("kw,action", [
    (dict(trigger="auto", asked_at=100, running={"at": 90}, drafts=[50]), "coalesce"),
    (dict(trigger="auto", asked_at=100, running={"at": 10}, drafts=[50]), "defer"),   # lease ran out
    (dict(trigger="answers", asked_at=40, running=None, drafts=[50]), "skip"),
    (dict(trigger="owner", asked_at=40, running=None, drafts=[50, 70, 80, 90]), "run"),
    (dict(trigger="auto", asked_at=0, running=None, drafts=[]), "run"),
    (dict(trigger="answers", asked_at=95, running=None, drafts=[90]), "defer"),
    (dict(trigger="answers", asked_at=3000, running=None, drafts=[100, 200, 300, 400]), "defer"),
    (dict(trigger="answers", asked_at=3000, running=None, drafts=[400]), "run"),
])
def test_decide(kw, action):
    now = kw.pop("now", 3000 if kw["asked_at"] >= 3000 else 100)
    d = pg.decide(now=now, lease=60, gap=60, per_hour=4, **kw)
    assert d["action"] == action, d


def test_burst_replay_one_draft_and_one_follow_up():
    """19:20:45–19:22:16: three resume/replan requests → ONE draft runs, the others coalesce;
    the coalesced one asked before the running draft started is dropped (it is covered)."""
    running, drafts, actions = None, [], []
    for t in (0.0, 7.0, 29.0):
        d = pg.decide(now=t, trigger="auto", asked_at=t, running=running, drafts=drafts)
        actions.append(d["action"])
        if d["action"] == "run":
            running = {"at": t}
    assert actions == ["run", "coalesce", "coalesce"]


def test_admit_coalesces_and_done_returns_only_later_requests(monkeypatch):
    state = {"g": {}}

    class Cur:
        def execute(self, sql, args=()):
            self.sql = sql
            if sql.startswith("UPDATE"):
                state["g"] = args[0].adapted
        def fetchone(self):
            return {"g": dict(state["g"])}

    class Ctx:
        def __enter__(self):
            return Cur()
        def __exit__(self, *a):
            return False

    class DB:
        def get_cursor(self):
            return Ctx()
    monkeypatch.setattr(pg, "_db", lambda: DB())
    monkeypatch.setattr(pg, "draft_times", lambda t, i: [])
    a = pg.admit("t", "i", {"key": "auto", "asked_at": 1.0})
    assert a["action"] == "run" and state["g"]["running"]
    b = pg.admit("t", "i", {"key": "replan:9", "asked_at": 2.0, "note": "n2"})
    assert b["action"] == "coalesce" and state["g"]["again"]["trigger"] == "owner"
    again = pg.done("t", "i", started_at=1.5)
    assert again and again["note"] == "n2" and "running" not in state["g"]
    pg.admit("t", "i", {"key": "auto", "asked_at": 1.0})
    pg.admit("t", "i", {"key": "auto", "asked_at": 1.2})
    assert pg.done("t", "i", started_at=1.5) is None     # asked before the draft started


def test_run_plan_job_never_drafts_when_coalesced(monkeypatch):
    from initiatives import gates
    monkeypatch.setattr(pg, "admit", lambda *a, **k: {"action": "coalesce", "why": "x",
                                                      "delay": 0})
    called = []

    async def draft(*a, **k):
        called.append(1)
        return {}
    monkeypatch.setattr(gates, "draft_plan", draft)
    asyncio.run(gates.run_plan_job({"id": "j", "payload": {"tenant_id": "t",
                                                           "initiative_id": "i"}}, None))
    assert called == []


def test_run_plan_job_defers_with_delay(monkeypatch):
    from initiatives import gates
    monkeypatch.setattr(pg, "admit", lambda *a, **k: {"action": "defer", "why": "min gap",
                                                      "delay": 42.0, "trigger": "answers"})
    seen = {}
    monkeypatch.setattr(gates, "schedule_plan", lambda *a, **k: seen.update(k))
    asyncio.run(gates.run_plan_job({"id": "j", "payload": {"tenant_id": "t", "initiative_id": "i",
                                                           "asked_at": 5.0}}, None))
    assert seen["delay_s"] == 42.0 and seen["trigger"] == "answers" and seen["asked_at"] == 5.0


# ── constraints ────────────────────────────────────────────────────────────

def _arch(i, key, rec, cat=None, reuse=None):
    return {"id": i, "decision_type": "technical_approach", "subject_kind": "architecture",
            "subject_key": key, "outcome": "answer: ok", "title": "",
            "raci_snapshot": {"arch": {"cat": cat or key.rsplit(":", 1)[-1], "recommended": rec,
                                       **({"reuse": reuse} if reuse else {})},
                              "arch_accepted": True}}


ROWS = [
    {"id": 151, "decision_type": "charter_item", "title":
     "نظام التصميم يُنسخ من Main App وBackend V1 ليبدو المنتج مثلهما"},
    {"id": 152, "decision_type": "charter_item", "title":
     "academyId حقل إلزامي يُرسل مع كل طلب ويُعزل به بيانات كل أكاديمية"},
    {"id": 154, "decision_type": "charter_item", "title": "المستخدمين الأساسيين: أصحاب الأكمي"},
    _arch(159, "plan:158:language_framework",
          "FunnelsBack: ASP.NET Core Web API (C#) on .NET. Funnels Front: Angular (TypeScript)."),
    _arch(183, "change:160:database", "FunnelsBack ما إلو قاعدة بيانات خاصة للقمعات. بيانات القمعات "
          "بتضل بقاعدة Backend V1، وما منعمل جداول أو migrations جديدة إلها."),
    {"id": 191, "decision_type": "scope_change", "subject_kind": "architecture",
     "subject_key": "change:153:scope_rule", "title": "", "outcome": "answer: Backend V1 مسموح "
     "نضيف فيه endpoints ناقصة للقمعات بس، بدون ما نغيّر الموجود. AI Project و Main App بيضلوا "
     "للقراءة فقط.", "raci_snapshot": {"arch": {"cat": "scope_rule"}, "arch_accepted": False}},
    _arch(195, "plan:193:reuse_funnel", "funnel: REUSE what already exists",
          reuse={"noun": "funnel", "choice": "reuse"}),
    _arch(300, "plandiff:199:8", "drop all the listed items on purpose", cat="plandiff"),
]


def _cons():
    return cs.from_rows(ROWS, REPOS)


def test_from_rows_funnels_decisions():
    got = {(c["kind"], c.get("repo") or c.get("field") or c.get("noun") or c.get("family") or "")
           for c in _cons()}
    assert ("design_system", "") in got
    assert ("required_field", "academyId") in got
    assert ("add_only", "Acme Backend V1") in got
    assert ("read_only", "Acme AI Project") in got and ("read_only", "Acme Main App") in got
    assert ("read_only", "Acme Backend V1") not in got
    assert ("no_storage", "FunnelsBack") in got and ("no_storage", "Acme Backend V1") not in got
    langs = {(c["repo"], c["family"]) for c in _cons() if c["kind"] == "language"}
    assert langs == {("FunnelsBack", "csharp"), ("Funnels Front", "typescript")}
    assert ("reuse_storage", "funnel") in got
    assert ("note", "") in got                                   # #154: honest, not checked
    assert not [c for c in _cons() if c["id"] == 300]            # the diff card is no decision


def test_from_rows_no_false_language_subject_or_negated_change():
    rows = [_arch(194, "plan:193:language_framework", "نمشي حسب كلامك — «البناء في FunnelsBack "
                  "(API) وFunnels Front (واجهة)» (مش Acme Python Backend V2)"),
            _arch(187, "change:162:data_access", "FunnelsBack بيوصل للقمعات عن طريق الـAPI تبع "
                  "Backend V1، بدون وصول مباشر لقاعدة V1.")]
    got = cs.from_rows(rows, REPOS + ["Acme Python Backend V2"])
    assert not [c for c in got if c["kind"] == "language"]
    assert [(c["kind"], c["repo"]) for c in got if c["kind"] == "no_storage"] ==         [("no_storage", "FunnelsBack")]
    v1 = {"title": "V1: additive endpoint", "repo": "Acme Backend V1",
          "brief": "Add one new endpoint scoped by academyId. Do not change existing endpoints."}
    assert not cs.spec_problems([v1], _cons())


def test_spec_violations_plan_and_split():
    cons = _cons()
    ui = {"title": "صفحة قائمة القمعات في Funnels Front", "repo": "Funnels Front",
          "brief": "صفحة تستدعي GET قائمة القمعات وتعرضها"}
    errs = cs.spec_problems([ui], cons)
    assert any("design system" in e and "#151" in e for e in errs)
    ok = {**ui, "brief": ui["brief"] + " using the design-system tokens and ds-button"}
    assert not [e for e in cs.spec_problems([ok], cons) if "#151" in e]
    db = {"title": "Add FunnelsDbContext", "repo": "FunnelsBack",
          "brief": "Create FunnelsDbContext and the first migration with a Funnels table"}
    assert any("#183" in e for e in cs.spec_problems([db], cons))
    v1 = {"title": "V1: rewrite the existing funnels controller", "repo": "Acme Backend V1",
          "brief": "modify the existing FunnelsController routes"}
    assert any("only allows ADDING" in e for e in cs.spec_problems([v1], cons))
    api = {"title": "GET funnels endpoint", "repo": "FunnelsBack", "brief": "Add GET /funnels"}
    assert any("academyId" in e for e in cs.spec_problems([api], cons))
    assert not cs.spec_problems([{**api, "brief": "Add GET /funnels scoped by academyId"}], cons)
    ro = {"title": "Main App: add a funnels menu", "repo": "Acme Main App", "brief": "x"}
    assert any("read-only" in e for e in cs.spec_problems([ro], cons))
    assert not [e for e in cs.spec_problems([ro], cons, skip=("read_only",)) if "read-only" in e]


def test_card_lines_and_brief_block():
    cons = _cons()
    plan = _plan(("goal 1", "", [], [
        {"title": "صفحة قائمة القمعات", "repo": "Funnels Front", "brief": "list page"},
        {"title": "GET funnels", "repo": "FunnelsBack", "brief": "endpoint with academyId"}]),
        ("goal 2", "", [], []))
    ar = cs.card_lines(plan, cons, "ar")
    assert ar[0].startswith("📌 القرارات الملزمة") and "✗ نظام التصميم" in ar[1]
    assert "✓ academyId بكل طلب" in ar[1] and "باقي الأهداف (1)" in "\n".join(ar)
    blk = cs.brief_block({"title": "صفحة", "repo": "Funnels Front", "brief": ""}, cons)
    assert "#151" in blk and "NOT done" in blk and "#152" not in blk.split("Also binding")[0]


def _f(name, patch, status="added"):
    return {"filename": name, "status": status, "patch": patch}


def test_completion_problems_from_real_changes():
    cons = _cons()
    ui_es = {"title": "list page", "repo": "Funnels Front", "brief": ""}
    bare = [_f("src/app/funnels.component.ts",
               "+@Component({template: '<button class=\"btn\">Create funnel</button>'})"),
            _f("src/styles.scss", "+.btn { background: #6E2BA1; }", "modified")]
    v = cs.completion_problems(ui_es, "Funnels Front", bare, cons)
    assert [x["id"] for x in v] == [151]
    assert any("raw colours" in e for e in v[0]["evidence"])
    good = [_f("src/app/funnels.component.html", "+<ds-button variant=\"primary\">إنشاء</ds-button>")]
    assert not cs.completion_problems(ui_es, "Funnels Front", good, cons)
    be = {"title": "x", "repo": "FunnelsBack", "brief": ""}
    mig = [_f("Funnels.Api/Migrations/2026_Init.cs", "+migrationBuilder.CreateTable(\"Funnels\")"),
           _f("Funnels.Api/Controllers/F.cs", "+[HttpPost]\n+public IActionResult Create() {}"),
           _f("tools/seed.py", "+print(1)")]
    kinds = {x["kind"] for x in cs.completion_problems(be, "FunnelsBack", mig, cons)}
    assert {"no_storage", "required_field", "language", "reuse_storage"} <= kinds
    v1 = [_f("ACA.API/Controllers/FunnelsController.cs", "-old line\n+new line", "modified")]
    assert {x["kind"] for x in cs.completion_problems(
        {"repo": "Acme Backend V1", "title": "x"}, "Acme Backend V1", v1, cons)} == \
        {"add_only"}
    add = [_f("ACA.API/Controllers/FunnelSaveController.cs",
              "+[HttpPost]\n+public IActionResult Save(int academyId) {}")]
    assert not cs.completion_problems({"repo": "Acme Backend V1", "title": "x"},
                                      "Acme Backend V1", add, cons)


def test_on_finished_blocks_and_asks_one_card(monkeypatch):
    from initiatives import approvals, plan_store
    cons = _cons()
    executed, events, asked = [], [], []

    class DB:
        def execute(self, sql, args=()):
            executed.append((sql, args))
            return 1
    monkeypatch.setattr(cs, "_db", lambda: DB())
    monkeypatch.setattr(cs, "_checked_before", lambda es: False)
    monkeypatch.setattr(cs, "collect", lambda t, i: cons)
    monkeypatch.setattr(cs, "_repo_of_pr", lambda t, u, d: d)
    monkeypatch.setattr(plan_store, "event", lambda e, k, d: events.append((k, d)))

    async def ask(**kw):
        asked.append(kw)
        return 77
    monkeypatch.setattr(approvals, "ask_open_question", ask)
    es = {"id": 60, "epic_id": 5, "status": "pr_open", "title": "صفحة قائمة القمعات",
          "repo": "Funnels Front", "brief": "b",
          "pr_urls": ["https://github.com/Acme/funnelsfront/pull/6"]}
    out = asyncio.run(cs.on_finished("t", {"id": "i"}, es, fetch=lambda u: [
        _f("src/app/list.component.html", "+<button>Create funnel</button>")]))
    assert out["held"] and out["question"] == 77
    assert "status = 'blocked'" in executed[0][0] and "FIX REQUIRED" in executed[0][1][0]
    assert events[0][0] == cs.EVENT and events[0][1]["violations"][0]["id"] == 151
    q = asked[0]
    assert q["subject_kind"] == "epic_spec" and q["subject_key"] == "60"
    assert q["question_ar"].startswith("⛔ الخطوة «صفحة قائمة القمعات» ما خلصت")
    assert cs.SNAP_KEY in q["snapshot_extra"]


def test_on_finished_unverified_retries_next_tick(monkeypatch):
    from initiatives import plan_store
    monkeypatch.setattr(cs, "_checked_before", lambda es: False)
    monkeypatch.setattr(cs, "collect", lambda t, i: _cons())
    events = []
    monkeypatch.setattr(plan_store, "event", lambda e, k, d: events.append(k))
    es = {"id": 1, "epic_id": 2, "status": "pr_open", "repo": "Funnels Front", "title": "page",
          "pr_urls": ["https://github.com/a/b/pull/1"]}
    out = asyncio.run(cs.on_finished("t", {"id": "i"}, es, fetch=lambda u: None))
    assert not out["held"] and events == []


def test_merge_waits_for_check(monkeypatch):
    class DB:
        def fetch_one(self, sql, args=()):
            return {"tenant_id": "t", "initiative_id": "i"}
    monkeypatch.setattr(cs, "_db", lambda: DB())
    monkeypatch.setattr(cs, "_checked_before", lambda es: False)
    monkeypatch.setattr(cs, "collect", lambda t, i: _cons())
    assert cs.merge_allowed({"id": 1, "epic_id": 2}) is False
    monkeypatch.setattr(cs, "collect", lambda t, i: [{"kind": "note", "id": 1, "text": "x"}])
    assert cs.merge_allowed({"id": 1, "epic_id": 2}) is True
    monkeypatch.setattr(cs, "_checked_before", lambda es: True)
    assert cs.merge_allowed({"id": 1, "epic_id": 2}) is True


def test_accept_exception_answer(monkeypatch):
    from initiatives import plan_store
    ran, notes = [], []

    class DB:
        def execute(self, sql, args=()):
            ran.append(sql)
            return 1
    monkeypatch.setattr(cs, "_db", lambda: DB())
    monkeypatch.setattr(plan_store, "epic_spec", lambda t, i: {"id": i, "epic_id": 3,
                                                               "title": "page"})
    monkeypatch.setattr(plan_store, "record_note", lambda **k: notes.append(k))
    monkeypatch.setattr(plan_store, "event", lambda *a: None)
    q = {"id": 5, "subject_key": "60", "raci_snapshot": {cs.SNAP_KEY: {"violations": [
        {"id": 151}]}}}
    assert cs.on_answer("t", "i", q, "retry", "u") is None          # 🔧 = the default retry path
    assert cs.on_answer("t", "i", q, "مقبولة هيك", "u") == {"constraint_exception": 60}
    assert "status = 'pr_open'" in ran[0] and "#151" in notes[0]["title"]


def test_spec_fix_card_kind_and_buttons():
    from chat import actions, cards
    dec = {"source": "question:squad", "subject_kind": "epic_spec",
           "raci_snapshot": {cs.SNAP_KEY: {"violations": []}}}
    assert cards.decision_kind(dec) == "spec_fix"
    ar = cards.build("spec_fix", "x", lang="ar")
    assert [a.label for a in ar.actions][:2] == ["🔧 صلّحها", "✅ مقبولة هيك"]
    assert actions.command_for("spec_fix", "accept", "i", 9) == ("answer", "i 9 accept")
    assert actions.command_for("spec_fix", "retry", "i", 9) == ("answer", "i 9 retry")
    assert cs.accept_answer("accept") and not cs.accept_answer("retry")


def test_architecture_answered_skips_plandiff(monkeypatch):
    from initiatives import architecture
    monkeypatch.setattr(architecture, "_rows", lambda t, i, s=None: [
        {"id": 1, "subject_key": "plandiff:7:2", "outcome": "answer: ok",
         "raci_snapshot": {"arch": {"cat": "plandiff", "recommended": "drop all"}}},
        {"id": 2, "subject_key": "plan:7:auth", "outcome": "answer: ok",
         "raci_snapshot": {"arch": {"cat": "auth", "recommended": "JWT"}}}])
    assert [a["id"] for a in architecture.answered("t", "i")] == [2]
    assert architecture.label("plandiff", "ar") == "تغييرات الخطة"
