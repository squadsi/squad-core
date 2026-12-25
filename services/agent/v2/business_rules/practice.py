"""Well-known domain practice (Squad fix C, 2026-11-17) - PURE, general, every tenant.

The rules a domain expert expects without being told. Each one is stated with a one-line WHY so the planner,
the executor and the requester can see it is not invented. The model may add more (business_rules.rules asks
it to state each with a why); this table is the floor offered for the domain, and the whole answer when the
model is unavailable.

Entry: {"id", "domain", "text", "why", "level": "must"|"advice", "test": "journey"|"unit"|"manual",
        "check": how a test proves it, "decision" | "decision_ref": the business choice it depends on}

A decision is a business choice the code and the request may not settle (block vs warn, ratios ...).
"safe": True = the recommended default is safe to apply without asking (Squad never asks then).
"""
from __future__ import annotations

import re
from typing import Any

# domain -> trigger regex over the request (+ feature term). English + the Arabic words owners use.
TRIGGERS: dict = {
    "funnel": r"\bfunnels?\b|\bup-?sells?\b|\bdown-?sells?\b|\border[- ]?bumps?\b|\bone[- ]click\b|\boffer ladder\b"
              r"|فانل|فنل|قمع|ابسيل|أبسيل|اب سيل|داونسيل|داون سيل|اوردر بمب|أوردر بمب|عرض إضافي|عرض اضافي",
    "pricing": r"\bpric(?:e|es|ing)\b|\bdiscounts?\b|\bcoupons?\b|\bpromo(?:tion)? codes?\b|\bcurrenc(?:y|ies)\b"
               r"|سعر|أسعار|اسعار|تسعير|خصم|كوبون|عملة|عملات",
    "payment": r"\bpayments?\b|\bcheckout\b|\bpay\b|\bcharge[sd]?\b|\bstripe\b|\bpaypal\b|\brefunds?\b|\binvoices?\b"
               r"|دفع|الدفع|بطاقة|استرجاع|استرداد|فاتورة|فواتير",
    "booking": r"\bbook(?:ing|ings|ed)?\b|\bappointments?\b|\btime ?slots?\b|\breservations?\b|\bconsultation\b"
               r"|حجز|حجوزات|موعد|مواعيد|استشارة",
    "subscription": r"\bsubscriptions?\b|\brecurring\b|\bmembership\b|\brenewal\b|اشتراك|اشتراكات|عضوية|تجديد",
    "inventory": r"\binventory\b|\bstock\b|\bseats?\b|\bcapacity\b|مخزون|مقاعد",
    "assessment": r"\bquiz(?:zes)?\b|\bexams?\b|\bgrades?\b|\bcertificates?\b|اختبار|امتحان|شهادة|شهادات",
}
_TRIG = {d: re.compile(rx, re.I) for d, rx in TRIGGERS.items()}
# English words the code of each domain uses (code-rule relevance for requests written in any language)
KEYWORDS: dict = {
    "funnel": ["upsell", "downsell", "bump", "offer", "ladder", "price", "currency", "checkout", "step", "publish"],
    "pricing": ["price", "currency", "discount", "coupon", "amount", "total"],
    "payment": ["payment", "checkout", "charge", "refund", "paid", "invoice", "stripe"],
    "booking": ["booking", "slot", "seat", "capacity", "appointment", "timezone", "past"],
    "subscription": ["subscription", "plan", "renewal", "period", "active"],
    "inventory": ["stock", "quantity", "seat", "capacity"],
    "assessment": ["quiz", "exam", "score", "answer", "certificate", "completion"],
}

_LADDER_Q = {"key": "price_ladder_enforcement",
             "question": "When a funnel's offers break the price ladder (a Downsell priced above its Upsell, or an "
                         "Upsell / Downsell that is the main product again), should publishing be blocked, or "
                         "should the funnel publish with a warning?",
             "question_ar": "إذا عروض الفانل كسرت سُلّم الأسعار (داونسيل أغلى من الأبسيل، أو أبسيل / داونسيل هو نفس "
                            "المنتج الأساسي)، نمنع النشر ولا ينتشر الفانل مع تحذير؟",
             "options": ["Block publishing until it is fixed", "Publish, but show a warning to the owner"],
             "options_ar": ["امنع النشر لحتى ينصلح", "خلّيه ينتشر بس مع تحذير لصاحب الفانل"],
             "default": 0, "safe": False,
             "why": "blocking changes what existing owners can publish; warning lets a wrong ladder go live."}

RULES: list = [
    # ── funnels / offer ladders ──────────────────────────────────────────────────────────────────────────────
    {"id": "funnel.downsell_below_upsell", "domain": "funnel", "level": "must", "test": "journey",
     "text": "A Downsell must be cheaper than the Upsell it follows.",
     "why": "a Downsell is the cheaper fallback shown after the buyer says no to the Upsell; a pricier one makes "
            "no sense and loses the sale.",
     "check": "publish a funnel whose Downsell price is above its Upsell price -> refused (or warned, per the "
              "decision) with a reason the owner can read",
     "decision": _LADDER_Q},
    {"id": "funnel.same_currency", "domain": "funnel", "level": "must", "test": "journey",
     "text": "Every paid offer in one funnel (main product, Order Bump, Upsell, Downsell) uses the same currency.",
     "why": "the buyer pays in one checkout; mixed currencies make totals and one-click charges wrong.",
     "check": "publish a funnel with an Upsell priced in another currency -> refused with a currency reason"},
    {"id": "funnel.no_main_product_twice", "domain": "funnel", "level": "must", "test": "journey",
     "text": "The main product is never offered again as the Order Bump, Upsell or Downsell of the same funnel.",
     "why": "the buyer already owns it after the first checkout; selling it twice charges them twice.",
     "check": "set the Upsell product = the main product and publish -> refused (or warned, per the decision)",
     "decision_ref": "price_ladder_enforcement"},
    {"id": "funnel.card_once", "domain": "funnel", "level": "must", "test": "manual",
     "text": "The card is asked once: Order Bump / Upsell / Downsell charges reuse the payment method of the main "
             "checkout (one click), and post-purchase offers are shown only after that payment succeeded.",
     "why": "asking for the card again kills post-purchase conversion, and offering before payment sells "
            "add-ons to someone who never paid.",
     "check": "walk checkout -> Upsell as a visitor: no second card form; the Upsell page needs a paid order"},
    {"id": "funnel.offer_ratios", "domain": "funnel", "level": "advice", "test": "unit",
     "text": "An Order Bump is usually about 10-30% of the main product's price, an Upsell about 1-3x.",
     "why": "a bump is an impulse add-on and an Upsell a step up; far outside these ranges converts poorly.",
     "check": "the price-ladder check gives advice (never a block) outside these ranges"},
    {"id": "funnel.no_dead_end", "domain": "funnel", "level": "must", "test": "journey",
     "text": "Every funnel step leads somewhere: each offer has a 'yes' and a 'no' next step and the path ends "
             "on a thank-you page.",
     "why": "a visitor on a step with no next action is stuck and the sale is lost.",
     "check": "a visitor walks the funnel to a thank-you page"},
    # ── pricing ──────────────────────────────────────────────────────────────────────────────────────────────
    {"id": "pricing.positive_amounts", "domain": "pricing", "level": "must", "test": "unit",
     "text": "Prices are positive amounts (0 only for an explicitly free product), kept as decimal / minor units, "
             "never floating point.",
     "why": "negative or float prices produce wrong charges and rounding errors in totals.",
     "check": "saving a negative price is refused; sums of prices stay exact"},
    {"id": "pricing.discount_floor", "domain": "pricing", "level": "must", "test": "unit",
     "text": "A discount or coupon never takes a total below zero, and one coupon applies once per order.",
     "why": "a negative total or a stacked coupon gives the product away or pays the buyer.",
     "check": "a 120% coupon, or the same coupon twice, is refused / capped at 0"},
    {"id": "pricing.shown_equals_charged", "domain": "pricing", "level": "must", "test": "journey",
     "text": "The price and currency the buyer sees are exactly what is charged.",
     "why": "charging another amount than shown is a billing dispute (and illegal in many markets).",
     "check": "the checkout amount equals the displayed offer price"},
    # ── payment ──────────────────────────────────────────────────────────────────────────────────────────────
    {"id": "payment.card_never_stored", "domain": "payment", "level": "must", "test": "manual",
     "text": "Card numbers are entered only in the payment provider's form and never stored or logged by the "
             "product (keep the provider's token).",
     "why": "storing card data puts the product in PCI scope and is a breach risk.",
     "check": "no card field posts to the product's own API; logs carry no card data"},
    {"id": "payment.idempotent_charge", "domain": "payment", "level": "must", "test": "unit",
     "text": "A charge is idempotent: a double click, a retry or a repeated webhook never charges twice.",
     "why": "duplicate charges are the most common payment complaint.",
     "check": "the same payment intent / webhook processed twice creates one charge and one order"},
    {"id": "payment.access_after_confirmed", "domain": "payment", "level": "must", "test": "unit",
     "text": "Access is granted only after the provider confirms the payment (webhook / server check), not on the "
             "browser redirect.",
     "why": "a redirect can be faked or abandoned; access without a confirmed payment is free product.",
     "check": "opening the success URL without a confirmed payment grants nothing"},
    {"id": "payment.refund_cap", "domain": "payment", "level": "must", "test": "unit",
     "text": "Refunds never exceed what was paid for the order.",
     "why": "over-refunding is a direct loss.",
     "check": "refunding more than the paid amount is refused"},
    # ── booking ──────────────────────────────────────────────────────────────────────────────────────────────
    {"id": "booking.no_double_booking", "domain": "booking", "level": "must", "test": "journey",
     "text": "A slot is never booked beyond its capacity, also when two people book at the same moment.",
     "why": "double booking means two people show up for one seat.",
     "check": "book the last seat twice -> the second booking is refused (e.g. 409)"},
    {"id": "booking.timezone", "domain": "booking", "level": "must", "test": "unit",
     "text": "Times are stored in UTC and shown in the viewer's (or the owner's configured) time zone, correct "
             "across daylight-saving changes.",
     "why": "a wrong time zone sends people to the meeting an hour (or a day) off.",
     "check": "a slot set at 10:00 in the owner's zone shows 10:00 there and the right local time elsewhere"},
    {"id": "booking.no_past", "domain": "booking", "level": "must", "test": "journey",
     "text": "Nobody can book a slot in the past or outside the owner's availability.",
     "why": "such bookings can never be honoured.",
     "check": "booking yesterday's slot is refused"},
    {"id": "booking.cancel_frees", "domain": "booking", "level": "advice", "test": "journey",
     "text": "Cancelling a booking frees its seat.",
     "why": "otherwise cancelled bookings block real buyers.",
     "check": "cancel, then book the same seat -> accepted"},
    # ── subscription ─────────────────────────────────────────────────────────────────────────────────────────
    {"id": "subscription.one_active", "domain": "subscription", "level": "must", "test": "unit",
     "text": "A customer has at most one active subscription per plan.",
     "why": "two active subscriptions to the same plan bill the customer twice.",
     "check": "subscribing again to an active plan does not create a second active subscription"},
    {"id": "subscription.access_to_period_end", "domain": "subscription", "level": "advice", "test": "unit",
     "text": "Cancelling keeps access until the end of the paid period.",
     "why": "the customer paid for that period.",
     "check": "after cancelling, access ends at the period end, not immediately"},
    # ── inventory / capacity ─────────────────────────────────────────────────────────────────────────────────
    {"id": "inventory.never_negative", "domain": "inventory", "level": "must", "test": "unit",
     "text": "Stock / seats never go below zero, also under concurrent orders.",
     "why": "selling what does not exist creates orders that cannot be fulfilled.",
     "check": "two orders for the last unit -> one succeeds, one is refused"},
    # ── assessment ───────────────────────────────────────────────────────────────────────────────────────────
    {"id": "assessment.server_scoring", "domain": "assessment", "level": "must", "test": "unit",
     "text": "Scores are computed on the server and correct answers are not sent to the browser before the "
             "attempt is submitted.",
     "why": "client-side scoring or exposed answers make every result forgeable.",
     "check": "the learner's quiz payload has no correct-answer field"},
    {"id": "assessment.certificate_after_completion", "domain": "assessment", "level": "must", "test": "unit",
     "text": "A certificate is issued only when the completion criteria are met.",
     "why": "a certificate anyone can get is worthless to the owner's students.",
     "check": "requesting a certificate before completion is refused"},
]

# practice id -> what a code rule that already enforces it looks like (code + message), for the deterministic
# "covered by code" check (the model's own covered_by_code is kept when it gives one).
COVERS: dict = {
    "funnel.downsell_below_upsell": r"downsell\W*(?:not\W*cheaper|pricier|above|higher|more\W*expensive)",
    "funnel.no_main_product_twice": r"(?:upsell|downsell|bump)\W*same\W*(?:as\W*main|product)|product\W*repeated",
    "funnel.same_currency": r"currency\W*mismatch|mixed\W*currenc",
    "funnel.no_dead_end": r"next\W*(?:yes|no|sequential)?\W*step\W*missing|missing\W*next\W*action|dead\W*end",
    "funnel.offer_ratios": r"bump\W*too\W*expensive|upsell\W*too\W*high",
    "pricing.positive_amounts": r"price\W*(?:required|must be positive|negative)|positive\W*price",
    "pricing.discount_floor": r"coupon\W*(?:already|twice|exceeds)|total\W*(?:below|negative)",
    "booking.no_double_booking": r"(?:slot|seat|capacity)\W*(?:full|taken|exceed)|double\W*book|already\W*booked",
    "booking.no_past": r"(?:slot|booking|time)\W*(?:in\W*the\W*)?past",
    "payment.idempotent_charge": r"already\W*(?:been\W*)?paid|idempoten|duplicate\W*charge",
    "inventory.never_negative": r"out\W*of\W*stock|insufficient\W*(?:stock|quantity)",
    "subscription.one_active": r"already\W*subscribed|active\W*subscription\W*exists",
}
_COVERS = {k: re.compile(v, re.I) for k, v in COVERS.items()}

_BY_ID = {r["id"]: r for r in RULES}
_DECISIONS = {r["decision"]["key"]: r["decision"] for r in RULES if isinstance(r.get("decision"), dict)}


def domains(text: Any) -> list:
    """PURE. The practice domains a text is about (table order)."""
    s = str(text or "")
    return [d for d, rx in _TRIG.items() if rx.search(s)]


def keywords(ds: list) -> list:
    """PURE. The code words of these domains (deduped, table order)."""
    out: list = []
    for d in ds or []:
        out += [w for w in KEYWORDS.get(d, []) if w not in out]
    return out


def for_domains(ds: list) -> list:
    """PURE. Copies of the practice entries of these domains."""
    want = set(ds or [])
    return [dict(r) for r in RULES if r["domain"] in want]


def by_id(rid: str) -> dict:
    return dict(_BY_ID.get(str(rid or "")) or {})


def decision_of(rule: dict) -> dict:
    """PURE. The decision a rule depends on (its own, or the shared one it refers to); {} when none."""
    if not isinstance(rule, dict):
        return {}
    if isinstance(rule.get("decision"), dict):
        return rule["decision"]
    return dict(_DECISIONS.get(str(rule.get("decision_ref") or "")) or {})


def covered_by(rid: str, code: list) -> str:
    """PURE. The code rule (code or message) that already enforces practice rule 'rid' ('' when none)."""
    rx = _COVERS.get(str(rid or ""))
    if not rx:
        return ""
    for c in code or []:
        hay = f"{c.get('code') or ''} {c.get('text') or ''}".replace("_", " ")
        if rx.search(hay):
            return str(c.get("code") or c.get("text") or "")[:120]
    return ""


__all__ = ["COVERS", "KEYWORDS", "RULES", "TRIGGERS", "by_id", "covered_by", "decision_of", "domains", "for_domains",
           "keywords"]
