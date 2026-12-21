"""test_projects_inventory_terms — the capability query library (R4.2)."""
from __future__ import annotations

from initiatives import inventory_terms as it


def _pay():
    return it.build_plan(name="Payments", goal="customers pay online with Tamara and Stripe",
                         charter={"scope_in": ["checkout", "refunds"],
                                  "scope_out": ["coupons"]})


def test_payments_pack_selected_from_charter_text_en_and_ar():
    assert _pay().pack == "payments"
    assert it.build_plan(name="الدفع", goal="الدفع الإلكتروني").pack == "payments"
    assert it.build_plan(name="Loyalty", goal="points for buyers").pack == ""


def test_sql_terms_are_literals_without_noisy_words():
    p = _pay()
    assert "pay" not in p.sql_terms           # would match every "display"/"payload"
    assert "subscription" not in p.sql_terms  # rxjs Subscription in every Angular file
    assert "transaction" not in p.sql_terms   # DB transactions
    assert {"stripe", "tamara", "payment", "checkout", "webhook"} <= set(p.sql_terms)
    assert len(p.sql_terms) <= 40


def test_strong_regex_precision():
    s = _pay().strong()
    for hit in ("TamaraGatewayService.cs", "POST v1/funnel-payments/stripe-webhook",
                "checkout.component.ts", "ProccessPaymentV4FromCartCommand",
                "subscription-checkout.component.html", "ACA_DEF_Paytabs"):
        assert s.search(hit), hit
    for miss in ("display: block", "this.sub = new Subscription()", "BeginTransaction()",
                 "user-profile.component.ts"):
        assert not s.search(miss), miss


def test_providers_detected():
    p = _pay()
    assert p.providers_in("class TamaraGateway : ITamara; StripeClient") == {"tamara", "stripe"}
    assert p.providers_in("ACA_DEF_Tap table and TapPaymentGateway") == {"tap"}
    assert "tap" not in p.providers_in("onTap() metaphor tape")
    assert p.providers_in("") == set()


def test_scope_out_is_in_the_jev_question():
    assert "coupons" in _pay().question
    assert "ONLINE PAYMENT" in _pay().question


def test_generic_capability_uses_charter_words_and_llm_terms_are_weak():
    p = it.build_plan(name="Loyalty points", goal="Reward buyers with points on each purchase",
                      llm_terms=["incentive", "x", "DROP TABLE;", "loyalty"])
    assert p.pack == "" and "loyalty" in p.charter_terms and "points" in p.charter_terms
    assert p.llm_terms == ["incentive", "loyalty"] and "incentive" in p.sql_terms
    assert p.strong().search("LoyaltyService") and not p.strong().search("IncentiveBanner")
    assert "Loyalty points" in p.question


def test_clean_llm_terms():
    assert it.clean_llm_terms(["Stripe", "stripe", "ab", "a%b", "pay out", 3, None]) == [
        "stripe", "pay out"]


def test_role_for():
    r = it.role_for
    assert r("src/app/x/tamara.component.spec.ts", ["file"]) == "test"
    assert r("ACA.Services.Tests/EngagementServiceTests.cs", ["class"]) == "test"
    assert r("ACA.Data/Migrations/20260806075041_AddIsLiveToTamara.cs", ["class"]) == "migration"
    assert r("sso/Controllers/StripeWebhookController.cs", ["endpoint"]) == "webhook"
    assert r("AcmeAPI/settings.py", ["env_var"]) == "config"
    assert r("MAS.Data/Models/MAS_ORD_Refunds.cs", ["class"]) == "data_model"
    assert r("src/app/views/checkout/checkout.component.ts", ["function"]) == "checkout_ui"
    assert r("ACA.Services/Services/TamaraGatewayService.cs", ["class"]) == "integration"


def test_exclusions():
    for p in ("node_modules/stripe/index.js", "dist/main.js", "src/assets/i18n/ar.json",
              "src/styles/payment.scss", "wwwroot/lib/x.js", "a/b.min.js"):
        assert it.EXCLUDE_RX.search(p), p
    assert not it.EXCLUDE_RX.search("src/app/payment/payment.service.ts")
