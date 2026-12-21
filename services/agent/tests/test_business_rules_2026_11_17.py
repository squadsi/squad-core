"""Squad fix C (2026-11-17): business acceptance rules before planning - code rules + domain practice + request,
must/advice, journey/unit/manual, ONE question only for an open unsafe decision. Fixtures modelled on the
Acme funnel price-ladder case (the old code let a Downsell priced above its Upsell publish)."""
from __future__ import annotations

import asyncio
import json

from v2.business_rules import code_rules as cr
from v2.business_rules import io as bio
from v2.business_rules import practice as pr
from v2.business_rules import rules as R

LADDER_REQ = ("The funnel wizard must check the main course price against the Upsell, Downsell and Order Bump "
              "prices and advise the owner")
VALIDATOR_CS = '''
public class FunnelPublishValidator {
    public List<FunnelPublishError> Validate(Funnel f) {
        if (f.Steps.Count == 0) errors.Add(new FunnelPublishError { rule = "steps_required",
            message = "Add at least one step before publishing" });
        if (bump != null && bump.Price <= 0) errors.Add(new FunnelPublishError { rule = "order_bump_price_required",
            message = "Set a positive price on the Order Bump" });
        return errors;
    }
}
'''
LADDER_CS = '''
public static class FunnelPriceLadder {
    public static IEnumerable<FunnelPublishError> Check(Funnel f) {
        if (down.Price > up.Price) yield return new FunnelPublishError { rule = "downsell_price_above_upsell",
            message = "The Downsell must be cheaper than the Upsell" };
    }
}
'''


def _fake_model(rules):
    def call(system, prompt):
        assert "BUSINESS ACCEPTANCE RULES" in system
        return json.dumps({"domain": "funnel", "rules": rules})
    return call


def _ladder_answer(covered=""):
    return [
        {"text": "A Downsell must be cheaper than the Upsell it follows.", "source": "practice",
         "practice_id": "funnel.downsell_below_upsell", "level": "must", "test": "journey",
         "check": "publish with a Downsell above the Upsell -> refused", "covered_by_code": covered,
         "why": "a Downsell is the cheaper fallback"},
        {"text": "The main product is never sold again as Upsell / Downsell / Order Bump.", "source": "practice",
         "practice_id": "funnel.no_main_product_twice", "level": "must", "test": "journey", "covered_by_code": ""},
        {"text": "All offers use the main product's currency.", "source": "practice",
         "practice_id": "funnel.same_currency", "level": "must", "test": "journey"},
        {"text": "Order Bump about 10-30% of the main price.", "source": "practice",
         "practice_id": "funnel.offer_ratios", "level": "advice", "test": "unit"},
        {"text": "The wizard shows the advice next to the price fields.", "source": "request", "level": "must",
         "test": "manual"},
    ]


# ── practice / code rules ────────────────────────────────────────────────────────────────────────────────────
def test_practice_domains_en_ar_and_routine():
    assert pr.domains(LADDER_REQ)[:2] == ["funnel", "pricing"]
    assert "funnel" in pr.domains("بدي الداونسيل يكون أرخص من الأبسيل بالفانل")
    assert "booking" in pr.domains("add appointment booking to the consultation funnel")
    assert pr.domains("change the header button colour to orange and fix the footer typo") == []
    assert pr.domains("rename the Facebook login label") == []
    assert all(r.get("why") and r.get("level") in ("must", "advice") and r.get("test") in R.TESTS for r in pr.RULES)
    assert pr.decision_of(pr.by_id("funnel.no_main_product_twice"))["key"] == "price_ladder_enforcement"


def test_code_rules_extract_validators_constraints_and_skip_tests():
    src = [("ACA.Services/Funnels/FunnelPublishValidator.cs", VALIDATOR_CS),
           ("ACA.Services.Tests/FunnelPublishValidatorTests.cs", VALIDATOR_CS.replace("steps_required", "x_y_z")),
           ("ACA.Data/Data/DataContext.cs",
            "b.HasIndex(x => new { x.SlotId, x.UserId }).IsUnique();\nb.HasCheckConstraint(\"CK_Price\", \"[Price] > 0\");"),
           ("prisma/schema.prisma", "model Booking {\n  id Int @id\n  @@unique([slotId, email])\n}"),
           ("src/Validators/PriceValidator.cs", "RuleFor(x => x.Price).GreaterThan(0);"),
           ("src/app/home.component.ts", "const x = 1;")]
    got = cr.extract(src, ["funnel"])
    codes = {r["code"] for r in got}
    assert {"steps_required", "order_bump_price_required"} <= codes and "x_y_z" not in codes
    every = cr.extract(src)
    texts = " | ".join(r["text"] for r in every)
    assert "unique (SlotId, UserId)" in texts and "check [Price] > 0" in texts and "unique (slotId, email)" in texts
    assert "Set a positive price on the Order Bump" in texts and texts.count("Add at least one step") == 1
    assert "Price GreaterThan(0)" in texts
    assert any("FunnelPublishValidator.cs" in ln for ln in cr.render(got))


# ── normalize / the ONE question ─────────────────────────────────────────────────────────────────────────────
def _rec(text=LADDER_REQ, covered="", code=None, answer=None):
    practice = pr.for_domains(pr.domains(text))
    return R.normalize({"rules": answer if answer is not None else _ladder_answer(covered)}, request=text,
                       practice=practice, code=code or [], term="funnel")


def test_normalize_ids_levels_and_one_question_for_old_code():
    rec = _rec()
    assert [r["id"] for r in rec["rules"]] == ["BR-1", "BR-2", "BR-3", "BR-4", "BR-5"]
    assert rec["rules"][3]["level"] == "advice" and rec["rules"][0]["test"] == "journey"
    q = R.pick_question(rec)
    assert q and q["key"] == "price_ladder_enforcement" and q["rule_ids"] == ["BR-1", "BR-2"]   # ONE, shared
    assert q["options"][q["default"]].startswith("Block")


def test_no_question_when_code_request_or_answer_settles_it():
    assert R.pick_question(_rec(covered="downsell_price_above_upsell")) is not None   # BR-2 still open
    both = _ladder_answer("downsell_price_above_upsell")
    both[1]["covered_by_code"] = "same_product_upsell"
    assert R.pick_question(_rec(answer=both)) is None                               # code settles it
    assert R.pick_question(_rec(text=LADDER_REQ + " and block publishing when the ladder is wrong")) is None
    q = R.pick_question(_rec())
    answered = R.clarified(LADDER_REQ, q, "2")
    assert "Publish, but show a warning" in answered
    rec = _rec(text=answered)
    assert R.pick_question(rec) is None and rec["rules"][0]["decision"]["chosen"].startswith("Publish")


def test_never_asks_for_safe_default_or_advice_and_fallback_without_model():
    safe = [{"text": "Bump ratio", "level": "must", "test": "unit",
             "decision": {"key": "r", "question": "Which ratio?", "options": ["10-30%", "5-50%"], "default": 0,
                          "safe": True}},
            {"text": "Advice only", "level": "advice", "test": "unit",
             "decision": {"key": "a", "question": "Block or warn?", "options": ["Block", "Warn"], "safe": False}}]
    assert R.pick_question(_rec(answer=safe)) is None
    fb = R.normalize({}, request=LADDER_REQ, practice=pr.for_domains(["funnel"]), code=[], term="funnel")
    assert fb["source"] == "fallback" and any("Downsell" in r["text"] for r in fb["rules"])
    assert R.pick_question(fb)["key"] == "price_ladder_enforcement"


def test_question_text_and_answer_mapping():
    q = R.pick_question(_rec())
    en = R.question_text(q, "en")
    assert en.startswith("❓ One question before I plan:") and "(recommended)" in en and "go with 1" in en
    ar = R.question_text(q, "ar")
    assert "سؤال واحد" in ar and "أنصح فيه" in ar and "امنع النشر" in ar
    assert R.map_answer(q, "1") == q["options"][0] and R.map_answer(q, "٢") == q["options"][1]
    assert R.map_answer(q, "تمام") == q["options"][0] and R.map_answer(q, "just warn me") == q["options"][1]
    assert R.answered(R.clarified("x", q, "1")) == {"price_ladder_enforcement": q["options"][0]}


# ── renderings ───────────────────────────────────────────────────────────────────────────────────────────────
def test_planner_executor_journey_and_table():
    code = cr.extract([("V1/FunnelPublishValidator.cs", VALIDATOR_CS)], ["funnel"])
    rec = _rec(code=code)
    sec = R.planner_section(rec)
    assert sec.startswith("## BUSINESS ACCEPTANCE RULES") and "BR-1 [must · journey · practice]" in sec
    assert "Why:" in sec and "steps_required" in sec and "Decision: Block publishing" in sec
    law = R.executor_law(rec)
    assert "BR-1" in law and "BR-4" not in law                                   # advice is not law
    goals = R.journey_goals(rec)
    assert goals[0].startswith("RULE BR-1 (must)") and len(goals) == 3           # journey-testable only
    rows = [{"journey": "o", "actor": "owner", "ok": False, "steps": [
        {"id": "BR-1-reject-pricier-downsell", "ok": False, "detail": "POST /publish -> HTTP 200 (expected 422)"},
        {"id": "BR-2-same-product", "ok": True, "detail": "HTTP 422"}]}]
    t = R.table(rec, rows)
    assert "| BR-1 A Downsell" in t and "❌ POST /publish" in t and "✅" in t and "— not walked" in t
    assert "☐ unit test" in t and "☐ manual check" in t
    assert R.failed_must(rec, rows) == ["BR-1"]


def test_plan_missing_and_directive():
    rec = _rec()
    plan = {"machine_plan": {"files_to_modify": ["FunnelPriceLadder.cs"]},
            "steps": ["BR-1 + BR-2 in FunnelPriceLadder", "BR-3: not in this step - done by the V1 todo"]}
    assert R.plan_missing(rec, plan) == []                                        # manual BR-5 is not required
    miss = R.plan_missing(rec, {"steps": ["BR-1 in the validator"]})
    assert [r["id"] for r in miss] == ["BR-2", "BR-3"]
    assert "BR-2" in R.plan_directive(miss) and "Resubmit submit_plan" in R.plan_directive(miss)
    covered = _rec(covered="downsell_price_above_upsell")                     # code already enforces BR-1
    assert [r["id"] for r in R.plan_missing(covered, {"steps": ["BR-2 BR-3"]})] == []


# ── IO / hooks ───────────────────────────────────────────────────────────────────────────────────────────────
def test_generate_uses_model_once_and_skips_routine(monkeypatch):
    calls = []

    def call(system, prompt):
        calls.append(json.loads(prompt))
        return json.dumps({"rules": _ladder_answer()})
    rec = bio.generate("t1", LADDER_REQ, call=call, term="funnel",
                       code=cr.extract([("V1/FunnelPublishValidator.cs", VALIDATOR_CS)]))
    assert len(calls) == 1 and calls[0]["practice_candidates"] and calls[0]["code_rules"]
    assert rec["source"] == "model" and rec["question"] == "price_ladder_enforcement"
    none = bio.generate("t1", "fix the footer typo", call=call, term="", code=[])
    assert none["rules"] == [] and none["source"] == "none" and len(calls) == 1


class _Orch:
    def __init__(self):
        self.sent = []

    async def wa_send(self, phone, msg, channel, chat_id):
        self.sent.append(msg)


def _stub_session(monkeypatch, stored):
    from clarification import state as cs
    from v2.orchestration import session_manager as sm
    monkeypatch.setattr(sm, "update", lambda sid, **kw: stored.setdefault(sid, {}).update(kw.get("data") or {}))
    monkeypatch.setattr(cs, "open_clarification", lambda **kw: stored.setdefault("clar", kw) and "clar_1")
    monkeypatch.setattr(cs, "record_answer_and_advance", lambda **kw: None)


def test_ask_once_then_answer_is_final(monkeypatch):
    stored: dict = {}
    _stub_session(monkeypatch, stored)
    n = {"gen": 0}

    def gen(tenant, text, ws="", **kw):
        n["gen"] += 1
        practice = pr.for_domains(pr.domains(text))
        return R.normalize({"rules": _ladder_answer()}, request=text, practice=practice, code=[])
    monkeypatch.setattr(bio, "generate", gen)
    orch = _Orch()
    asked = asyncio.run(bio.ask(orch, session_id="s1", text=LADDER_REQ, phone="p", channel="slack", chat_id="c",
                                tenant_id="t1", workspace_id="w", lang="en"))
    assert asked and len(orch.sent) == 1 and orch.sent[0].count("❓") == 1
    assert stored["s1"][R.KEY]["rules"] and stored["clar_1"]["clar_kind"] == bio.KIND
    pending = {"id": "clar_1", "data": {**stored["clar_1"], "original_text": LADDER_REQ}}
    text = bio.on_answer(pending, "1")
    assert R.ANSWER_MARK in text and "Block publishing" in text
    again = asyncio.run(bio.ask(orch, session_id="s2", text=text, phone="p", channel="slack", chat_id="c",
                                tenant_id="t1", workspace_id="w"))
    assert again is False and len(orch.sent) == 1                                 # never a second question
    routine = asyncio.run(bio.ask(orch, session_id="s3", text="fix the footer typo", phone="p", channel="slack",
                                  chat_id="c", tenant_id="t1", workspace_id="w"))
    assert routine is False and n["gen"] == 2                                     # routine: no model call
    assert bio.on_answer({"data": {"clar_kind": "other"}}, "1") is None


def test_ensure_once_per_spec_and_planner_section(monkeypatch):
    import v2.spec as vspec
    specs = {"spec_1": {"id": "spec_1", "user_message": LADDER_REQ, "analysis": {}}}
    monkeypatch.setattr(vspec, "get_spec", lambda sid: specs.get(sid))
    monkeypatch.setattr(vspec, "update_spec", lambda sid, analysis=None, **k: specs[sid]["analysis"].update(analysis))
    n = {"gen": 0}

    def gen(tenant, text, ws="", **kw):
        n["gen"] += 1
        return _rec(text)
    monkeypatch.setattr(bio, "generate", gen)
    bio._MEM.clear()
    sess = {"id": "s1", "tenant_id": "t1", "data": {"spec_id": "spec_1"}}
    rec = asyncio.run(bio.aensure(sess, LADDER_REQ))
    bio.ensure(sess, LADDER_REQ)
    assert n["gen"] == 1 and rec["rules"] and specs["spec_1"]["analysis"][R.KEY] is rec
    from v2.orchestration import planner_protected as pp
    ctx = asyncio.run(pp.acompose("docs", user_message=LADDER_REQ, session=sess))
    prot, _clip, _tail = pp.split(ctx)
    assert "## BUSINESS ACCEPTANCE RULES" in prot and prot.index("## Original user request") < prot.index("BR-1")
    assert "BR-1" in bio.executor_law_for({"spec_id": "spec_1"}, "p1")
    assert bio.plan_directive(session=sess, spec={"id": "spec_1"}, plan_obj={"steps": ["nothing"]})
    assert bio.plan_directive(session=sess, spec={"id": "spec_1"},
                              plan_obj={"steps": ["BR-1 BR-2 BR-3 here"]}) == ""
    from v2.journey import run as jrun
    goals = jrun.goals_of(specs["spec_1"] | {"acceptance_criteria": ["the wizard advises"]})
    assert goals[0].startswith("RULE BR-1") and goals[-1] == "the wizard advises"
    bio._MEM.clear()


def test_plan_gate_enforce_returns_rules_directive(monkeypatch):
    from v2.contracts import consolidate_gate as cg
    from v2.contracts import plan_gate as pg
    from v2.contracts import plan_scope_gate as psg
    monkeypatch.setattr(pg, "autofill_missing_bindings", lambda **k: 0)
    monkeypatch.setattr(pg, "find_plan_contract_violations", lambda **k: [])
    monkeypatch.setattr(psg, "violations", lambda **k: [])
    monkeypatch.setattr(cg, "violations", lambda **k: [])
    spec = {"id": "spec_x", "analysis": {R.KEY: _rec()}}
    d = pg.enforce(session={"tenant_id": "t"}, spec=spec, plan_obj={"steps": ["edit the validator"]},
                   project_id="p")
    assert d and d.startswith("## BUSINESS RULES - repair pass") and "BR-1" in d
    ok = pg.enforce(session={"tenant_id": "t"}, spec=spec, plan_obj={"steps": ["BR-1, BR-2, BR-3"]},
                    project_id="p")
    assert ok is None


def test_journey_section_lists_rules():
    from v2.journey import verdict as vd
    rec = {"status": vd.NOT_RUN, "reason": "not enough memory", "rows": [], "business_rules": _rec()}
    sec = vd.section(rec)
    assert "Journey not run" in sec and "#### 📏 Business rules" in sec and "BR-1" in sec
    assert "📏" not in vd.section({"status": vd.NOT_RUN, "reason": "x", "rows": []})
