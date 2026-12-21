"""Squad fix #5 (2026-11-16): feature domain map from code, consolidate-before-add plan gate, and the ONE
"extend or brand new?" question. Fixtures modelled on the Acme funnels forensics (rootcause.md RC1/RC2/RC5)."""
from __future__ import annotations

import asyncio
import inspect

from v2 import request_contradiction as rcx
from v2.contracts import consolidate_gate as cg
from v2.orchestration import feature_domain_io as fio
from v2.orchestration import feature_domain_map as fdm

V1, APP, AI = "p_v1", "p_app", "p_ai"
PROJECTS = {V1: {"name": "Acme V1"}, APP: {"name": "Acme Main App"}, AI: {"name": "Acme AI Project"}}
BASE = "${environment.API}"


def _cls(name, pid, path, props=(), ext=()):
    return {"k": "class", "n": name, "p": pid, "f": path, "props": list(props), "ext": list(ext)}


def _ep(method, path, pid, file, ext=()):
    return {"k": "endpoint", "n": path, "p": pid, "f": file, "m": method, "path": path, "ext": list(ext)}


NODES = [
    _cls("AIFunnelController", V1, "Controllers/AIFunnelController.cs"),
    _cls("AiFunnelGenerator", V1, "Services/Funnels/AiFunnelGenerator.cs"),
    _cls("FunnelStepPageSeeder", V1, "Services/Funnels/FunnelStepPageSeeder.cs"),
    _cls("FunnelPaymentsController", V1, "Controllers/FunnelPaymentsController.cs", ext=["stripe"]),
    _cls("FunnelStepGraphValidator", V1, "Services/Funnels/FunnelStepGraphValidator.cs"),
    _cls("FunnelGraphValidator", V1, "Services/Funnels/FunnelGraphValidator.cs"),
    _cls("FunnelLoopValidator", V1, "Services/Funnels/FunnelLoopValidator.cs"),
    _cls("FunnelStepProgressionValidator", V1, "Services/Funnels/FunnelStepProgressionValidator.cs"),
    _cls("ACA_FUN_Step", V1, "Models/Funnels/ACA_FUN_Step.cs",
         props=["nextStepOnYes", "nextStepOnNo", "nextStepId", "nextStepOrder", "routingRulesJson", "orderedStepIds"]),
    _cls("FunnelStepDto", V1, "Models/Funnels/FunnelStepDto.cs"),
    _cls("IFunnelService", V1, "Services/Funnels/IFunnelService.cs"),
    _cls("AiFunnelGenerator", AI, "acmeAI/Services/AiFunnelGenerator.cs"),
    _ep("POST", "/v1/funnel-ai/generate", V1, "Controllers/AIFunnelController.cs"),
    _ep("POST", "/v1/funnel-payments/checkout", V1, "Controllers/FunnelPaymentsController.cs", ext=["stripe"]),
    _ep("GET", "/v1/funnels/{id}/steps", V1, "Controllers/FunnelsController.cs"),
    _ep("POST", "/api/funnel/generate-structure", AI, "acmeAI/Controllers/FunnelController.cs"),
    {"k": "file", "n": "funnel.service.ts", "p": APP, "f": "src/app/funnels/funnel.service.ts", "hc": [
        {"m": "POST", "u": BASE + "/v1/funnel-ai/generate"},
        {"m": "POST", "u": BASE + "/v1/funnel-payments/checkout"},
        {"m": "GET", "u": BASE + "/v1/funnel-ai/guide-step"}]},
]
REFS = {"FunnelStepGraphValidator": [(V1, "Services/Funnels/FunnelService.cs"), (V1, "Startup.cs")],
        "FunnelStepProgressionValidator": [(V1, "Startup.cs")],
        "AiFunnelGenerator": [(V1, "Controllers/AIFunnelController.cs")]}
REASONING = """# Acme workspace
## Acme AI Project
- Funnel generation: frontend → AI Project generates the funnel structure.
## Acme V1
- Implementing Stripe checkout here is a mistake; payments go through the Auth Server.
- Bookings live in V1 and the Main App.
"""


def _map():
    return fdm.build("funnel", NODES, projects=PROJECTS, refs=REFS, reasoning=REASONING, shas={"Acme V1": "v1@abc"})


def _concept(m, key):
    return next(c for c in m["concepts"] if c["key"] == key)


# ── (a) the map ──────────────────────────────────────────────────────────────

def test_tokens_roles_caps():
    assert fdm.tokens("FunnelStepGraphValidator") == ["funnel", "step", "graph", "validator"]
    assert fdm.tokens("funnel-step-editor.component.ts") == ["funnel", "step", "editor"]
    assert fdm.role_of("AiFunnelGenerator") == "generator"
    assert fdm.cap_of("FunnelStepPageSeeder", "funnel") == "generation"
    assert fdm.cap_of("FunnelLoopValidator", "funnel") == "step-graph"
    assert fdm.cap_of("FunnelPaymentsController", "funnel") == "payment"
    assert not fdm.is_logic_class("FunnelStepDto") and not fdm.is_logic_class("IFunnelService")
    assert not fdm.is_logic_class("FunnelServiceTests", "tests/FunnelServiceTests.cs")


def test_route_matching_across_base_urls():
    assert fdm.route_segments(BASE + "/v1/funnel-ai/generate?x=1") == ["*", "funnel-ai", "generate"]
    assert fdm.routes_match(fdm.route_segments(BASE + "/v1/funnel-ai/generate"),
                            fdm.route_segments("/v1/funnel-ai/generate"))
    assert not fdm.routes_match(["funnel-ai", "guide-step"], ["funnel-ai", "generate"])
    assert fdm.routes_match(["funnels", "*", "steps"], fdm.route_segments("/funnels/{id}/steps"))
    assert fdm.routes_match(fdm.route_segments(BASE + "/" + BASE + "/analytics" + BASE),
                            fdm.route_segments("v1/funnels/{funnelId}/analytics"))
    assert not fdm.routes_match(fdm.route_segments(BASE + "/" + BASE + "/" + BASE + "/book"),
                                fdm.route_segments("Account/resend-code/{Id}"))


def test_map_owners_duplicates_calls():
    m = _map()
    gen = _concept(m, "generation")
    assert gen["owner"] == V1 and gen["owner_name"] == "Acme V1"       # front calls V1, not the AI project
    assert gen["canonical"]["name"] == "AiFunnelGenerator"
    assert any(o["name"] == "AiFunnelGenerator" and o["project"] == AI and o["same_name"] for o in gen["others"])
    pay = _concept(m, "payment")
    assert pay["owner"] == V1 and "stripe" in pay["ext"]
    graph = _concept(m, "step-graph")
    assert graph["canonical"]["name"] == "FunnelStepGraphValidator"          # most referenced
    unused = {o["name"] for o in graph["others"] if o["unused"]}
    assert {"FunnelGraphValidator", "FunnelLoopValidator"} <= unused
    assert [d["name"] for d in m["duplicate_names"]] == ["AiFunnelGenerator"]
    rep = m["representations"][0]
    assert rep["class"] == "ACA_FUN_Step" and {"nextStepOnYes", "nextStepId", "nextStepOrder"} <= set(rep["props"])
    assert m["calls"][0]["from"] == APP and m["calls"][0]["to"] == V1 and m["calls"][0]["n"] == 2
    assert [b["url"] for b in m["broken_calls"]] == [BASE + "/v1/funnel-ai/guide-step"]
    assert fdm.qualifies(m)
    assert not fdm.qualifies(fdm.build("funnel", NODES[:2], projects=PROJECTS))


def test_code_overrides_reasoning():
    m = _map()
    got = {(d["concept"], d["why"]) for d in m["doc_conflicts"]}
    assert ("generation", "routes it elsewhere") in got                     # "frontend -> AI Project"
    assert ("payment", "says it must not be there") in got                  # "Stripe checkout here is a mistake"
    assert not any("Bookings" in d["doc"] for d in m["doc_conflicts"])
    text = fdm.render(m)
    assert "FEATURE DOMAIN MAP" in text and "THIS MAP WINS" in text
    assert "CODE OVERRIDES DOC" in text and "uses Stripe" in text
    assert "Generation (AI / seeding): OWNER Acme V1" in text
    assert "guide-step" in text and "RULES:" in text and len(text) <= fdm.MAX_RENDER


def test_alias_patterns_short_names():
    pats = fdm.alias_patterns(PROJECTS)
    assert any(p.search("Implementing it in [V1] is wrong") for p in pats[V1])
    assert any(p.search("frontend → AI Project") for p in pats[AI])
    assert not any(p.search("an api call") for p in pats[APP])


# ── IO: feature pick + cache ───────────────────────────────────────────────

def test_candidate_terms_ar_en():
    assert "funnel" in fio.candidate_terms("بدي فانلز متل ClickFunnels")
    assert fio.candidate_terms("بدي الفانل يشتغل")[0] == "funnel"
    assert "existing" not in fio.candidate_terms("extend the existing funnel builder")
    assert fio.rank_terms({"funnel": {"n": 300}, "payment": {"n": 900}, "click": {"n": 2}},
                          ["payment", "click", "funnel"]) == ["funnel", "payment"]


def test_get_map_cache_and_refresh(monkeypatch):
    calls = {"build": 0}
    shas = {"v": {V1: {"acmev1": "aaaa1111"}}}
    monkeypatch.setattr(fio, "_projects", lambda t: {V1: {"name": "Acme V1", "workspace_id": "ws1"}})
    monkeypatch.setattr(fio, "_shas", lambda p: shas["v"])
    monkeypatch.setattr(fio, "_reasoning", lambda t, w: REASONING)
    monkeypatch.setattr(fio, "_doc_load", lambda *a: None)
    saved = []
    monkeypatch.setattr(fio, "_doc_save", lambda t, w, term, m: saved.append((w, term)))

    def fake_build(*a, **k):
        calls["build"] += 1
        return _map()
    monkeypatch.setattr(fio, "build_now", fake_build)
    monkeypatch.setattr(fio, "CHECK_S", 0)
    fio._MEM.clear()
    m1 = fio.get_map("t1", "funnel")
    m2 = fio.get_map("t1", "funnel")
    assert m1 is m2 and calls["build"] == 1 and saved == [("ws1", "funnel")]
    shas["v"] = {V1: {"acmev1": "bbbb2222"}}                          # a merge re-indexed V1
    fio.get_map("t1", "funnel")
    assert calls["build"] == 2
    assert fio.cache_key("funnel", {"a": 1}, "x") != fio.cache_key("funnel", {"a": 1}, "y")
    fio._MEM.clear()


def test_get_map_background_never_blocks(monkeypatch):
    import threading
    gate = threading.Event()
    monkeypatch.setattr(fio, "_projects", lambda t: {V1: {"name": "Acme V1", "workspace_id": "ws1"}})
    monkeypatch.setattr(fio, "_shas", lambda p: {V1: {"acmev1": "cccc3333"}})
    monkeypatch.setattr(fio, "_reasoning", lambda t, w: "")
    monkeypatch.setattr(fio, "_doc_load", lambda *a: None)
    monkeypatch.setattr(fio, "_doc_save", lambda *a: None)

    def slow_build(*a, **k):
        gate.wait(5)
        return _map()
    monkeypatch.setattr(fio, "build_now", slow_build)
    spawned = []
    real_spawn = fio._spawn
    monkeypatch.setattr(fio, "_spawn", lambda *a: spawned.append(real_spawn(*a)) or spawned[-1])
    fio._MEM.clear()
    assert fio.get_map("t2", "funnel", background=True) is None           # cold: built in a thread
    assert fio.get_map("t2", "funnel", background=True) is None and spawned[1] is None   # one build at a time
    gate.set()
    spawned[0].join(5)
    assert fio.get_map("t2", "funnel", background=True)["term"] == "funnel"
    fio._MEM.clear()


def test_for_planner_off_and_no_tenant(monkeypatch):
    assert fio.for_planner({}, "fix the funnel") == ""
    monkeypatch.setattr(fio, "pick_terms", lambda *a, **k: ["funnel"])
    assert fio.maps_for("t1", "funnel") == []


def test_planner_protected_carries_map(monkeypatch):
    from v2.orchestration import planner_protected as ppc
    monkeypatch.setattr(fio, "for_planner", lambda s, r, p=None: "## FEATURE DOMAIN MAP - \"funnel\" x")
    out = ppc.compose("docs", user_message="fix the funnel", session={"tenant_id": "t1"}, project={"id": V1})
    prot, _clip, _tail = ppc.split(out)
    assert "## FEATURE DOMAIN MAP" in prot and prot.index("## Original user request") < prot.index("FEATURE DOMAIN")


# ── (b) consolidate-before-add gate ────────────────────────────────────────

def _plan(create=(), modify=(), delete=(), text=""):
    return {"brief": text, "machine_plan": {"files_to_create": list(create), "files_to_modify": list(modify),
                                            "files_to_delete": list(delete)}}


def test_gate_rejects_parallel_validator():
    v = cg.check(_map(), _plan(create=["Services/Funnels/FunnelStepFlowValidator.cs"]))
    assert [x["kind"] for x in v] == [cg.CLASS]
    assert "FunnelStepGraphValidator" in v[0]["expected"] and "FunnelStepProgressionValidator" in v[0]["got"]
    v = cg.check(_map(), _plan(create=["Services/Funnels/FunnelCycleValidator.cs"]))   # loop-ish, concept words only
    assert v == [] or "FunnelLoopValidator" not in v[0]["got"]
    v = cg.check(_map(), _plan(create=["Services/Funnels/FunnelBranchGraphValidator.cs"]))
    assert v and "FunnelGraphValidator" in v[0]["got"] and "FunnelLoopValidator" in v[0]["got"]
    assert cg.check(_map(), _plan(create=["Services/Funnels/IFunnelStepFlowValidator.cs"])) == []   # interface
    assert cg.check(_map(), _plan(create=["Services/Funnels/CustomAmountValidator.cs"])) == []      # no concept


def test_gate_allows_retire_or_extend():
    m = _map()
    assert cg.check(m, _plan(create=["Services/Funnels/FunnelStepFlowValidator.cs"],
                             delete=["Services/Funnels/FunnelStepProgressionValidator.cs"])) == []
    assert cg.check(m, _plan(create=["Services/Funnels/FunnelStepFlowValidator.cs"],
                             modify=[{"path": "Services/Funnels/FunnelStepGraphValidator.cs"}],
                             text="FunnelStepGraphValidator delegates the flow rule to the new class")) == []
    assert cg.check(m, _plan(create=["Services/Funnels/FunnelStepFlowValidator.cs"],
                             modify=["Services/Funnels/FunnelStepGraphValidator.cs"], text="unrelated")) != []


def test_gate_second_generator_in_another_repo():
    v = cg.check(_map(), _plan(create=["acmeAI/Services/FunnelStructureGenerator.cs"]))
    assert v and v[0]["kind"] == cg.CLASS and "AiFunnelGenerator" in v[0]["got"]


def test_gate_same_file_same_project_is_not_a_duplicate():
    m = _map()
    assert cg.check(m, _plan(create=["Services/Funnels/AiFunnelGenerator.cs"]), project_id=V1) == []
    assert cg.check(m, _plan(create=["Services/AiFunnelGenerator.cs"]), project_id=AI) == []   # exists there
    v = cg.check(m, _plan(create=["src/Services/AiFunnelGenerator.cs"]), project_id=APP)
    assert v and "AiFunnelGenerator" in v[0]["got"]        # a 3rd one of the same name elsewhere


def test_gate_ignores_unrelated_and_ui_files():
    m = _map()
    assert cg.check(m, _plan(create=["Features/Funnels/Handlers/UpdateFunnelStepHandler.cs"])) == []
    assert cg.check(m, _plan(create=["Services/Courses/CourseValidator.cs"])) == []
    assert cg.check(m, _plan(create=["src/app/funnels/funnel-step-card.component.ts"])) == []
    assert cg.check(m, _plan(create=["Models/Funnels/FunnelStepDto2.cs", "README.md"])) == []


def test_gate_parallel_endpoint_and_field():
    m = _map()
    v = cg.check(m, _plan(text="Expose POST /api/funnels/generate in the AI service"))
    assert [x["kind"] for x in v] == [cg.ENDPOINT] and "/v1/funnel-ai/generate" in v[0]["expected"]
    assert cg.check(m, _plan(text="call POST /v1/funnel-ai/generate")) == []          # existing route
    assert cg.check(m, _plan(text="Add GET /v1/funnels/{id}/stats")) == []            # new resource
    v = cg.check(m, _plan(text="Add a new field nextStepRef to ACA_FUN_Step"))
    assert [x["kind"] for x in v] == [cg.FIELD] and "nextStepId" in v[0]["got"]
    assert cg.check(m, _plan(text="Add a new field nextStepRef and remove nextStepOrder, nextStepId, "
                                  "nextStepOnYes and nextStepOnNo")) == []


def test_plan_gate_enforce_uses_consolidate_directive(monkeypatch):
    from v2.contracts import plan_gate, plan_scope_gate, route_lock
    monkeypatch.setattr(route_lock, "load_contracts_durable", lambda s, sp: ([], None))
    monkeypatch.setattr(plan_scope_gate, "violations", lambda **k: [])
    monkeypatch.setattr(cg, "violations", lambda **k: cg.check(_map(), k["plan_obj"]))
    d = plan_gate.enforce(session={}, spec=None, plan_obj=_plan(create=["Services/Funnels/FunnelStepFlowValidator.cs"]),
                          project_id=V1, tenant_id="t1")
    assert d and "consolidate-before-add" in d and "contract-drift" not in d
    assert plan_gate.enforce(session={}, spec=None, plan_obj=_plan(create=["Services/X/Other.cs"]),
                             project_id=V1, tenant_id="t1") is None


def test_gate_flag_off(monkeypatch):
    assert cg.violations(session={"tenant_id": "t1"}, plan_obj=_plan(create=["A/FunnelXValidator.cs"]),
                         tenant_id="t1") == []


# ── (c) contradiction -> ONE question ────────────────────────────────────────

def test_detect_contradiction():
    assert rcx.detect("I want to build a new (total brand new) funnel builder.\nextend") == ("extend", "brand new")
    assert rcx.detect("Build it from scratch but keep the existing editor") is not None
    assert rcx.detect("بدي نظام فانلز جديد كليا بس تمديد الموجود") is not None
    assert rcx.detect("Add a brand new page using the existing components") is None
    assert rcx.detect("extend the existing funnel with upsell") is None
    assert rcx.detect("تمديد الاشتراك لشهر") is None
    assert rcx.detect("x brand new, extend it\n\n" + rcx.ANSWER_MARK + " Answer: 1") is None


def test_question_and_answers():
    q = rcx.question(("extend", "brand new"), "en")
    assert q.count("?") >= 1 and "1️⃣" in q and "2️⃣" in q and "\"extend\"" in q
    assert "سؤال واحد" in rcx.question(("تمديد الموجود", "جديد كليا"), "ar")
    assert rcx.map_answer("1").startswith("Extend what already exists")
    assert rcx.map_answer("٢").startswith("Build a new one and retire")
    assert rcx.map_answer("keep the existing one please").startswith("Extend")
    assert rcx.map_answer("something else") == "something else"


def test_on_answer_proceeds_once(monkeypatch):
    from clarification import gate
    from clarification import state as cstate
    rec = []
    monkeypatch.setattr(cstate, "record_answer_and_advance", lambda **k: rec.append(k["answer"]))
    pending = {"id": "clar_1", "clarification_round": 1,
               "data": {"clar_kind": rcx.KIND, "original_text": "total brand new funnel builder, extend it"}}
    d = asyncio.run(gate.evaluate_answer(session=pending, answer_text="2", tenant_id="t1"))
    assert isinstance(d, gate.Proceed) and rcx.ANSWER_MARK in d.text and "retire the old one" in d.text
    assert rec == ["2"] and rcx.detect(d.text) is None
    assert rcx.on_answer({"data": {"original_text": "x"}}, "1") is None


def test_ask_opens_one_clarification(monkeypatch):
    from clarification import state as cstate
    from v2.orchestration import session_manager
    sent, opened = [], []
    monkeypatch.setattr(cstate, "open_clarification", lambda **k: opened.append(k) or "clar_x")
    monkeypatch.setattr(session_manager, "update", lambda sid, data=None, **k: opened.append(data))

    class Orch:
        async def wa_send(self, *a):
            sent.append(a)
    ok = asyncio.run(rcx.ask(Orch(), text="total brand new funnel builder; extend the existing one", phone="p",
                             channel="slack", chat_id="c", tenant_id="t1", workspace_id="w"))
    assert ok and len(sent) == 1 and opened[1]["clar_kind"] == rcx.KIND
    assert not asyncio.run(rcx.ask(Orch(), text="add a coupon field", phone="p", channel="slack", chat_id="c",
                                   tenant_id="t1", workspace_id="w"))


def test_kickoff_asks_once():
    st = {"lang": "en"}
    a = rcx.kickoff_ask(st, ["I want to build a new (total brand new) funnel builder", "extend"])
    assert a and a["blocking"] and a["topic"] == rcx.KIND and "1️⃣" in a["suggestion"]
    assert rcx.kickoff_ask(st, ["brand new", "extend"]) is None


def test_kickoff_texts_ecbe33aaaa(monkeypatch):
    from initiatives import store
    monkeypatch.setattr(store, "list_decisions", lambda t, i, limit=80: [
        {"title": "♻️ Extend what exists, or build new? — funnel", "decided_at": "x", "decision_type": "reuse"},
        {"title": "قرار #482: تمديد الموجود فقط في V1 وMain App وAI Project", "decided_at": "x",
         "decision_type": "decision"}])
    ini = {"tenant_id": "t", "id": "ini_ecbe33aaaa", "name": "I want to build a new ( total brand new ) funnel builder"}
    st = {"lang": "ar", "turns": [{"role": "user", "text": "العملاء"}, {"role": "user", "text": "نعم"}]}
    a = rcx.kickoff_ask(st, rcx.kickoff_texts(ini, st))
    assert a and "سؤال" not in a["question"] and "brand new" in a["question"] and "تمديد الموجود" in a["question"]
