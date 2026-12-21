"""2026-11-03 (owner, Acme Funnels step 119 / PR acmev1#85, cards #445/#446):
a step that CHANGES existing endpoints delivers an endpoint change — bounds never demand a NEW
route for it, never block on empty evidence, one FIX block, one open card."""
from __future__ import annotations

import asyncio

import pytest

from initiatives import bounds_modify as bm
from initiatives import constraints
from initiatives import step_bounds as sb

S119 = {
    "id": 119, "epic_id": 31, "repo": "Acme Backend V1", "status": "pr_open",
    "title": "Return server-computed price from funnel payment endpoints and ignore client amounts",
    "brief": ("In Backend V1, wire the price calculator into the funnel payment checkout-intent, "
              "upsell-charge, and order-bump endpoints so the amount charged and the amount returned "
              "for display both come from the calculator. Any amount sent by the browser is ignored "
              "or rejected. Response shape changes are additive (new price fields) so existing "
              "consumers keep working.\n\nFIX REQUIRED — the previous attempt's PR broke binding "
              "decisions (the step is not done until each one holds):\n- #0 step bounds: its PR adds "
              "no endpoint — the endpoint this step is for is not in it — found: "),
    "pr_urls": ["https://github.com/Acme/acmev1/pull/85"],
}


def _f(name, status="modified", patch=""):
    return {"filename": name, "status": status, "patch": patch}


PR85 = [
    _f("ACA.API/Controllers/FunnelPaymentController.cs",
       patch="@@\n-        var amount = req.Amount;\n+        var price = await _calc.ComputeAsync(owner, step, ct);\n"
             "+        return Ok(new { price.AmountMinor, price.Currency, price.Lines });\n"),
    _f("ACA.API/Program.cs", patch="@@\n+builder.Services.AddScoped<FunnelOwnerResolver>();\n"),
    _f("ACA.Services/FunnelPricing/FunnelOwnerResolver.cs", "added",
       "@@\n+public sealed class FunnelOwnerResolver\n+{\n+}\n"),
    _f("ACA.Services/Services/FunnelCheckoutService.cs", patch="@@\n+// calc\n"),
    _f("ACA.Services/Services/FunnelUpsellService.cs", patch="@@\n+// calc\n"),
]


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    pass



def test_replay_step_119_no_violation():
    b = sb.bounds_for(S119)
    assert "endpoint" in b["kinds"]
    assert not bm.asks_new_endpoint(S119)
    assert sb.missing_deliverable(S119, b, PR85) == []


def test_true_missing_new_endpoint_still_flagged():
    es = {"id": 7, "repo": "Funnels Back", "title": "Add POST /funnels/{id}/publish endpoint",
          "brief": "Add a new endpoint that publishes a funnel."}
    assert bm.asks_new_endpoint(es)
    changes = [_f("src/Controllers/FunnelsController.cs", patch="@@\n+ // publish helper\n"),
               _f("src/Services/PublishService.cs", "added", "@@\n+class PublishService {}\n")]
    v = sb.missing_deliverable(es, sb.bounds_for(es), changes)
    assert len(v) == 1 and v[0]["check"] == "missing"
    assert v[0]["evidence"] and "FunnelsController.cs" in v[0]["en"]
    added = changes + [_f("src/Controllers/PublishController.cs", "added",
                          '@@\n+    [HttpPost("funnels/{id}/publish")]\n')]
    assert sb.missing_deliverable(es, sb.bounds_for(es), added) == []


def test_negated_new_endpoint_is_not_a_new_endpoint_ask():
    es = {"id": 8, "title": "Route checkout through the calculator endpoint",
          "brief": "Change the checkout flow; do not create a new endpoint."}
    assert not bm.asks_new_endpoint(es)
    es_ar = {"id": 9, "title": "Funnel owner resolver endpoint",
             "brief": "الحاسبة موجودة، ولا تُنشأ نقطة API جديدة."}
    assert not bm.asks_new_endpoint(es_ar)


def test_empty_evidence_is_uncertain_never_a_block():
    b = sb.bounds_for(S119)
    assert sb.missing_deliverable(S119, b, []) == []
    assert bm.proven([{"check": "missing", "pr": "", "en": "x"}]) == []
    keep = {"check": "missing", "pr": "", "evidence": ["a.cs"], "en": "x"}
    assert bm.proven([keep]) == [keep]


def test_change_step_without_endpoint_code_is_flagged_with_evidence():
    es = {**S119, "id": 120}
    v = sb.missing_deliverable(es, sb.bounds_for(es), [_f("docs/README.md")])
    assert len(v) == 1 and v[0]["evidence"] == ["docs/README.md"] and "README.md" in v[0]["en"]


def test_fix_block_never_twice():
    viol = [{"id": 0, "label": "step bounds", "text": "x", "evidence": ["a.cs"]}]
    once = constraints.fix_brief("Base brief.", viol)
    twice = constraints.fix_brief(once, viol)
    assert twice.count("FIX REQUIRED") == 1 and twice.startswith("Base brief.")
    assert "found: a.cs" in twice


def test_open_card_updated_in_place_not_reposted(monkeypatch):
    calls = {"ask": 0, "snap": [], "relaid": []}
    viol = [{"check": "missing", "en": "x", "evidence": ["a.cs"]}]
    monkeypatch.setattr(bm, "_cards", lambda t, e, k: [
        {"id": 445, "status": "active", "decided_by": "u", "raci_snapshot": {}},
        {"id": 446, "status": "proposed", "decided_by": None, "raci_snapshot": {}}])
    from chat import actions
    from initiatives import approvals, store

    async def fake_ask(**kw):
        calls["ask"] += 1
        return 999

    async def fake_relayout(t, **kw):
        calls["relaid"].append(kw.get("decision_id"))
        return []
    monkeypatch.setattr(approvals, "ask_open_question", fake_ask)
    monkeypatch.setattr(actions, "relayout_open", fake_relayout)
    monkeypatch.setattr(store, "get_decision", lambda t, d: {"id": d, "raci_snapshot": {"q": {}}})
    monkeypatch.setattr(store, "update_snapshot", lambda t, d, p: calls["snap"].append((d, p)))
    did = asyncio.run(bm.ask_once(tenant_id="t", initiative={"id": "i"}, question="en",
                                  question_ar="ar", subject_key="119",
                                  snapshot_extra={sb.SNAP_KEY: {"violations": viol}}))
    assert did == 446 and calls["ask"] == 0 and calls["relaid"] == [446]
    assert calls["snap"][0][1][sb.SNAP_KEY]["violations"] == viol


def test_same_finding_after_retry_says_so(monkeypatch):
    viol = [{"check": "missing", "en": "x", "evidence": ["a.cs"]}]
    monkeypatch.setattr(bm, "_cards", lambda t, e, k: [
        {"id": 445, "status": "active", "decided_by": "u",
         "raci_snapshot": {sb.SNAP_KEY: {"violations": viol}}}])
    from initiatives import approvals
    seen = {}

    async def fake_ask(**kw):
        seen.update(kw)
        return 446
    monkeypatch.setattr(approvals, "ask_open_question", fake_ask)
    en, ar = sb.bounds_card(S119["title"], viol, project="Funnels", goal=6, step_n=4)
    asyncio.run(bm.ask_once(tenant_id="t", initiative={"id": "i"}, question=en, question_ar=ar,
                            subject_key="119", snapshot_extra={sb.SNAP_KEY: {"violations": viol}}))
    assert "#445" in seen["question"] and "#445" in seen["question_ar"]


def test_ar_card_context_has_step_number_not_english_title():
    from chat import card_layout as cl
    from chat import cards
    viol = [{"check": "missing", "en": "x", "ar": "الـPR ما زاد ولا route", "evidence": ["a.cs"]}]
    _en, ar = sb.bounds_card(S119["title"], viol, project="بدي فانلز", goal=6, step_n=4)
    ctx = cl.strip_bidi(ar.split("\n")[1])
    assert ctx == "بدي فانلز · الهدف 6 · الخطوة 4"
    assert "Return" not in ar
    card = cards.build("spec_fix", ar, iid="i", did=446, lang="ar")
    assert card is not None and card.text.count("⛔") == 1
    labels = [b.label for b in card.actions]
    assert len(labels) == len(set(labels))


def test_progress_no_extra_stopped_line_for_a_carded_block():
    from initiatives import progress
    ms = [{"id": 57, "n": 6, "epic_id": 31, "specs": [
        {**S119, "status": "blocked", "spec_id": "s"},
        {"id": 120, "status": "failed", "spec_id": "t", "title": "x", "repo": "r"}]}]
    kinds = [(e["es"], e["kind"]) for e in progress.detect(ms) if e.get("es")]
    assert (119, "failed") not in kinds and (120, "failed") in kinds


def test_janitor_never_closes_the_redo_pr_for_the_superseded_one():
    p84 = "https://github.com/Acme/acmev1/pull/84"
    p85 = "https://github.com/Acme/acmev1/pull/85"
    bot = "squadcodeai[bot]"
    prs = [{"html_url": p84, "number": 84, "repo": "Acme/acmev1", "user": bot,
            "head": "squadcode/a"},
           {"html_url": p85, "number": 85, "repo": "Acme/acmev1", "user": bot,
            "head": "squadcode/b"}]
    redo = {"id": 119, "status": "executing", "pr_urls": [p84], "_superseded": [p84]}
    assert sb.supersede_plan([redo], prs, {"squadcode/b": 119}) == []
    done = {**redo, "status": "pr_open", "pr_urls": [p85]}
    plan = sb.supersede_plan([done], prs, {"squadcode/b": 119, "squadcode/a": 119})
    assert [(x["url"], x["replacement"]) for x in plan] == [(p84, p85)]


def test_squad_closed_pr_gets_no_closed_line():
    assert bm.closed_by_squad({"pull_request": {"merged": False},
                               "sender": {"login": "squadcodeai[bot]"}})
    assert not bm.closed_by_squad({"pull_request": {"merged": False},
                                   "sender": {"login": "alex"}})
