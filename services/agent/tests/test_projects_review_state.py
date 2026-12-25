"""test_projects_review_state — Phase 2b pure pieces: the review walk topics,
the overlay of owner decisions, reply → structured corrections (rules),
Jev candidates, the band second opinion, webhook coverage, WhatsApp report."""
from __future__ import annotations

import copy

from initiatives import inventory as inv
from initiatives import inventory_conflicts as conf
from initiatives import inventory_report as rep
from initiatives import review_state as rs
from initiatives.inventory_terms import PAYMENT_ROLE_VETO, build_plan


def _it(key, file, rel, *, health="working", prov=(), level="file", repo="acmev1",
        name=None, line=None, pid="p1"):
    return {"key": key, "level": level, "repo": repo, "repo_label": repo, "project_id": pid,
            "file": file, "relevance": rel, "health": health, "providers": list(prov),
            "item_name": name or file, "line": line, "role": "integration", "signals": [],
            "evidence": [f"evidence {key}"]}


def _report():
    items = [
        _it("k_tam", "ACA.Services/TamaraGatewayService.cs", 0.97, prov=["tamara"]),
        _it("k_pp", "ACA.Services/PaypalService.cs", 0.9, prov=["paypal"]),
        _it("k_pp2", "ACA.API/PaypalController.cs", 0.7, prov=["paypal"]),
        _it("k_dead", "ACA.Data/Models/Refunds.cs", 0.88, health="dead"),
        _it("k_uns", "ACA.Services/Old.cs", 0.6, health="uncertain"),
        _it("k_band", "ACA.Services/AffiliateService.cs", 0.58),
        _it("k_low", "ACA.Services/Coupon.cs", 0.3),
        _it("k_hook1", "ACA.API/FunnelPaymentsController.cs", 0.98, prov=["stripe"]),
        _it("k_hook2", "Controllers/StripeWebhookController.cs", 0.95, prov=["stripe"], repo="sso"),
    ]
    conflicts = [{"rule": "multiple_webhook_receivers", "provider": "stripe",
                  "repos": ["acmev1", "sso"],
                  "places": ["acmev1/ACA.API/FunnelPaymentsController.cs:402 (POST hook)",
                             "sso/Controllers/StripeWebhookController.cs:28 (POST hook)"]}]
    summary = rep.summarize(items, conflicts, 0.5, [])
    return {"initiative_id": "ini_1", "version": 2, "capability_label": "online payments",
            "items": items, "conflicts": conflicts, "summary": summary, "repos": [],
            "diff": {"first_run": True}}


# ── overlay ───────────────────────────────────────────────────────────────

def test_conflict_key_stable_across_place_moves():
    c = _report()["conflicts"][0]
    moved = dict(c, places=["x/y.cs:1"])
    assert rs.conflict_key(c) == rs.conflict_key(moved) and rs.conflict_key(c).startswith("cf_")
    assert rs.conflict_key(c) != rs.conflict_key(dict(c, provider="tamara"))


def test_conflict_item_keys_map_places_to_report_items():
    r = _report()
    assert rs.conflict_item_keys(r["conflicts"][0], r["items"]) == [["k_hook1"], ["k_hook2"]]


def test_overlay_applies_owner_decisions_and_is_idempotent():
    r = _report()
    links = [{"atlas_key": "k_pp", "status": "rejected", "decision_id": 7},
             {"atlas_key": "k_low", "status": "confirmed", "decision_id": 8},
             {"atlas_key": "k_dead", "status": "confirmed", "health_override": "working",
              "decision_id": 9}]
    ck = rs.conflict_key(r["conflicts"][0])
    res = {ck: {"label": "both used", "decision_id": 10, "resolution": "keep_all"}}
    o = rs.overlay(r, links, res)
    by = {i["key"]: i for i in o["items"]}
    assert by["k_pp"]["excluded"] and by["k_low"]["confirmed"]
    assert by["k_dead"]["health"] == "working" and by["k_dead"]["health_computed"] == "dead"
    assert o["conflicts"] == [] and o["resolved_conflicts"][0]["resolved"]["decision_id"] == 10
    assert o["summary"]["relevant_files"] == r["summary"]["relevant_files"]  # -1 excluded +1 confirmed
    assert o["summary"]["conflicts"] == 0 and o["summary"]["health"].get("dead", 0) == 0
    assert o["review"] == {"excluded": 1, "confirmed": 2, "health_overrides": 1, "notes": 0,
                           "resolved_conflicts": 1}
    again = rs.overlay(o, links, res)
    assert again["summary"] == o["summary"] and again["review"] == o["review"]
    # decisions withdrawn → the raw report comes back
    raw = rs.overlay(o, [], {})
    assert {i["key"]: i["health"] for i in raw["items"]}["k_dead"] == "dead"
    assert len(raw["conflicts"]) == 1 and not raw["resolved_conflicts"]
    assert r == _report()  # input never mutated


# ── topics ────────────────────────────────────────────────────────────────

def test_topics_order_and_skip_decided_items():
    o = rs.overlay(_report(), [{"atlas_key": "k_uns", "status": "confirmed",
                                "health_override": "working"}], {})
    kinds = [t["kind"] for t in rs.build_topics(o)]
    assert kinds == ["summary", "conflict", "dead", "band"]
    band = rs.build_topics(o)[-1]
    assert [e["key"] for e in band["items"]] == ["k_band", "k_pp2"]  # most doubtful first
    assert all(e["n"] == n for n, e in enumerate(band["items"], 1))


def test_topics_chunk_and_cap():
    r = _report()
    r["items"] += [_it(f"d{i}", f"Dead{i}.cs", 0.9, health="dead") for i in range(60)]
    t = [x for x in rs.build_topics(r) if x["kind"] == "dead"]
    assert len(t) == rs.MAX_ITEM_TOPICS and all(len(x["items"]) <= rs.TOPIC_ITEMS for x in t)
    assert t[0]["total_items"] == 61


def test_render_topic_plain_audience_has_no_paths():
    o = rs.overlay(_report(), [], {})
    st = rs.new_state(o, lang="en", user_id="u")
    st["idx"] = 2  # dead topic
    plain = rs.render_topic(st, o, technical=False)
    tech = rs.render_topic(st, o, technical=True)
    assert "Refunds.cs — acmev1" in plain and "ACA.Data/Models" not in plain
    assert "acmev1/ACA.Data/Models/Refunds.cs" in tech
    st["idx"] = 1
    conf_txt = rs.render_topic(st, o, technical=True)
    assert "Stripe" in conf_txt and "1. acmev1/ACA.API/FunnelPaymentsController.cs" in conf_txt
    st["lang"], st["idx"] = "ar", 0
    assert "رح يتراجع معك" in rs.render_topic(st, o, technical=False)
    st["idx"] = 99
    assert "خلصنا" in rs.render_topic(st, o, technical=False)


# ── reply → corrections (rules) ──────────────────────────────────────────

def _topic(kind):
    o = rs.overlay(_report(), [], {})
    return next(t for t in rs.build_topics(o) if t["kind"] == kind), o


def test_rules_numbers_and_verbs_en_ar():
    t, o = _topic("band")
    c = rs.rules_parse("2 isn't payments", t, o["items"], 0.5)
    assert len(c) == 1 and c[0]["action"] == "exclude" and c[0]["keys"] == ["k_pp2"]
    c = rs.rules_parse("١ مش تبع الدفع", t, o["items"], 0.5)
    assert c[0]["action"] == "exclude" and c[0]["keys"] == ["k_band"]
    c = rs.rules_parse("all correct", t, o["items"], 0.5)
    assert c[0]["action"] == "include" and set(c[0]["keys"]) == {"k_band", "k_pp2"}
    t, o = _topic("dead")
    c = rs.rules_parse("1 is still used", t, o["items"], 0.5)
    assert c[0]["action"] == "health" and c[0]["health"] == "working"
    c = rs.rules_parse("كلهم قديمين", t, o["items"], 0.5)
    assert c[0]["health"] == "dead"
    assert rs.rules_parse("hmm let me think", t, o["items"], 0.5) == []


def test_rules_rest_clause():
    o = rs.overlay(_report(), [], {})
    o["items"] += [_it(f"u{i}", f"U{i}.cs", 0.9, health="uncertain") for i in range(3)]
    t = next(x for x in rs.build_topics(o) if x["kind"] == "uncertain")
    c = rs.rules_parse("1 and 3 are alive, the rest old", t, o["items"], 0.5)
    assert [x["health"] for x in c] == ["working", "dead"]
    assert len(c[0]["keys"]) == 2 and len(c[1]["keys"]) == len(t["items"]) - 2


def test_rules_provider_everywhere():
    t, o = _topic("summary")
    c = rs.rules_parse("PayPal remove it", t, o["items"], 0.5)
    assert c[0]["action"] == "exclude" and set(c[0]["keys"]) == {"k_pp", "k_pp2"}
    assert "PayPal" in c[0]["label_en"] and "PayPal" in c[0]["label_ar"]
    c = rs.rules_parse("شيل باي بال", t, o["items"], 0.5)
    assert set(c[0]["keys"]) == {"k_pp", "k_pp2"}
    # a shared file naming several providers is NOT removed with one of them
    o["items"].append(_it("k_mix", "ACA.Services/PaymentsService.cs", 0.95,
                          prov=["paypal", "stripe"]))
    c = rs.rules_parse("PayPal remove it", t, o["items"], 0.5)
    assert "k_mix" not in c[0]["keys"]


def test_rules_conflict_old_new_and_keep_all():
    t, o = _topic("conflict")
    c = rs.rules_parse("1 is old, 2 is the new one", t, o["items"], 0.5)
    cf = c[0]["conflict"]
    assert c[0]["action"] == "resolve_conflict" and cf["resolution"] == "primary"
    assert cf["primary_keys"] == ["k_hook2"] and cf["old_keys"] == ["k_hook1"]
    c = rs.rules_parse("the new one is 1 and 2 is old", t, o["items"], 0.5)
    assert c[0]["conflict"]["primary_keys"] == ["k_hook1"]
    c = rs.rules_parse("both are used, different accounts", t, o["items"], 0.5)
    assert c[0]["conflict"]["resolution"] == "keep_all" and c[0]["conflict"]["key"] == t["ckey"]
    c = rs.rules_parse("2 isn't payments", t, o["items"], 0.5)
    assert c[0]["conflict"]["resolution"] == "exclude"
    assert c[0]["conflict"]["excluded_keys"] == ["k_hook2"]


def test_candidates_cover_topic_and_unclear():
    t, o = _topic("conflict")
    cands = rs.candidates(t, "the sso one is for the other product", o["items"], 0.5)
    assert {"keep_all", "p1", "p2", "x1", "x2", "note", "unclear"} <= set(cands)
    assert cands["unclear"][1] is None and cands["p2"][1]["conflict"]["primary_keys"] == ["k_hook2"]
    t, o = _topic("band")
    cands = rs.candidates(t, "paypal is not ours", o["items"], 0.5)
    assert "xp_paypal" in cands and "x_all" in cands and "a1" not in cands


# ── band second opinion (precision) ──────────────────────────────────────

def test_combine_veto_only_band_and_confident():
    veto = PAYMENT_ROLE_VETO
    assert inv.combine(0.6, "reporting", 0.9, 0.5, veto) < 0.5
    assert inv.combine(0.6, "reporting", 0.6, 0.5, veto) == 0.6        # not confident
    assert inv.combine(0.6, "payment_ui", 0.99, 0.5, veto) == 0.6      # not a veto purpose
    assert inv.combine(0.6, "test_mock", 0.99, 0.5, veto) == 0.6       # tests are kept
    assert inv.combine(0.9, "reporting", 0.99, 0.5, veto) == 0.9       # outside the band
    assert inv.combine(0.6, None, None, 0.5, veto) == 0.6


def test_plan_carries_charter_context_and_role_criteria():
    p = build_plan(name="Payments", goal="customers pay online with Tamara",
                   charter={"scope_in": ["checkout", "refunds"], "scope_out": ["coupons"]})
    ctx = p.charter_context()
    assert "project goal: customers pay online" in ctx and "in scope: checkout; refunds" in ctx
    assert "out of scope: coupons" in ctx
    assert "reporting" in p.role_criteria and "reporting" in p.role_veto
    assert "test_mock" not in p.role_veto
    it = {"repo": "r", "file": "f.cs", "level": "file", "symbols": [], "kinds": {}}
    assert "in scope: checkout" in inv.jev_state(it, p)


class _J:
    def __init__(self, purpose):
        self.calls, self.purpose = [], purpose

    def decide(self, dtype, state, evidence, **kw):
        self.calls.append((dtype, kw))
        if dtype == "inventory_role":
            return {"outcome": "confident", "verdict": self.purpose, "confidence": 0.95}
        return {"outcome": "confident", "value": 0.6, "confidence": 0.6, "verdict": None}


# ── webhook coverage (2a open item 4) ────────────────────────────────────

def _syms(n):
    return [{"id": i, "kind": "endpoint", "name": f"GET /v1/email/thing{i}/", "line": i,
             "providers": [], "signature": "", "snippet": ""} for i in range(n)]


def test_keep_symbols_keeps_webhook_beyond_cap():
    hook = {"id": 999, "kind": "endpoint", "name": "POST /v1/email/billing/webhook/stripe/",
            "line": 900, "providers": ["stripe"]}
    kept = inv.keep_symbols(_syms(80) + [hook], 60)
    assert len(kept) == 60 and hook in kept
    assert [s["line"] for s in kept] == sorted(s["line"] for s in kept)


def test_split_large_hooks_survive_total_cap():
    p = build_plan(name="Payments", goal="online payments")
    big = {"key": "kb", "project_id": "p", "repo": "a", "repo_label": "a", "file": "Big.cs",
           "role": "other", "providers": [], "symbols": [
               {"id": i, "kind": "function", "name": f"PayThing{i}", "line": i, "providers": [],
                "signature": "payment", "snippet": ""} for i in range(40)]}
    urls = {"key": "ku", "project_id": "p", "repo": "v2", "repo_label": "v2", "file": "urls.py",
            "role": "other", "providers": ["stripe"], "symbols": _syms(30) + [
                {"id": 77, "kind": "endpoint", "name": "POST /v1/email/billing/webhook/stripe/",
                 "line": 393, "providers": ["stripe"], "signature": "", "snippet": ""}]}
    info = {("p", "Big.cs"): {"symbols": 40, "lines": 4000}, ("p", "urls.py"): {"symbols": 31,
                                                                                "lines": 500}}
    out = inv.split_large([big, urls], info, p, total=5, per_file=30)
    assert any(o["item_name"] == "POST /v1/email/billing/webhook/stripe/" for o in out)
    assert len(out) <= 5


def test_webhook_conflict_sees_v2_billing_receiver():
    hooks = [
        {"key": "a", "level": "file", "repo": "acmev1", "file": "FunnelPaymentsController.cs",
         "providers": ["stripe"], "relevance": 0.98, "role": "webhook",
         "symbols": [{"kind": "endpoint", "name": "POST v1/funnel-payments/stripe-webhook",
                      "line": 402, "providers": ["stripe"]}]},
        {"key": "b", "level": "file", "repo": "sso", "file": "StripeWebhookController.cs",
         "providers": ["stripe"], "relevance": 0.95, "role": "webhook",
         "symbols": [{"kind": "endpoint", "name": "POST v1/payments/stripe-webhook", "line": 28,
                      "providers": ["stripe"]}]},
        {"key": "c", "level": "symbol", "item_kind": "endpoint", "repo": "v2",
         "file": "email_service/urls.py", "providers": ["stripe"], "relevance": 0.8,
         "symbols": [{"kind": "endpoint", "name": "POST /v1/email/billing/webhook/stripe/",
                      "line": 410, "providers": ["stripe"]}], "line": 410,
         "item_name": "POST /v1/email/billing/webhook/stripe/"}]
    cs, _ = conf.find(hooks, ["acmev1", "sso", "v2"])
    wh = [c for c in cs if c["rule"] == "multiple_webhook_receivers"][0]
    assert wh["repos"] == ["acmev1", "sso", "v2"] and len(wh["places"]) == 3


# ── WhatsApp report ──────────────────────────────────────────────────────

def test_whatsapp_report_is_short_with_paging():
    r = _report()
    r["items"] += [_it(f"x{i}", f"Some/Long/Path/File{i}.cs", 0.9, prov=["stripe"],
                       repo=f"repo{i % 9}") for i in range(200)]
    r["summary"] = rep.summarize(r["items"], r["conflicts"], 0.5, [])
    full = rep.render(r, technical=True)
    wa = rep.render_short(r, technical=True)
    assert len(full) > 4000 and len(wa) < 1900
    assert "/project review ini_1" in wa and "/project show ini_1 inventory tech 1" in wa
    plain = rep.render_short(r, technical=False)
    assert "tech 1" not in plain and ".cs" not in plain
    p1 = rep.render_tech_page(r, 1)
    assert "page 1/" in p1 and "inventory tech 2" in p1 and len(p1) < 3800
    last = rep.render_tech_page(r, 999)
    assert "inventory tech" not in last.split("\n")[-1]


def test_tech_appendix_hides_excluded_marks_owner():
    o = rs.overlay(_report(), [{"atlas_key": "k_pp", "status": "rejected"},
                               {"atlas_key": "k_tam", "status": "confirmed"}], {})
    t = rep.render_technical(o)
    assert "PaypalService.cs" not in t and "TamaraGatewayService.cs" in t and "✔owner" in t
    assert "Your corrections so far: 1 removed" in rep.render_plain(o)


def test_deepcopy_safe_overlay_on_stored_report():
    r = _report()
    snap = copy.deepcopy(r)
    rs.overlay(r, [{"atlas_key": "k_tam", "status": "rejected"}], {})
    assert r == snap
