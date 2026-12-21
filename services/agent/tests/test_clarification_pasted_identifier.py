"""Red→green pins for clarification_guard.clarification_asks_pasted_identifier.

2026-09-29 (SISA, planner) — spec_d322bb76 (founder rebuild-from-scratch Academy
subscription task, state=failed 0/3) pasted six Stripe price IDs verbatim
(price_1ToNnl…) plus the upgrade-timing answer, yet the planner asked the customer
to "provide (1) the six actual Stripe Price IDs … and (2) confirm [timing]". That
redundant clarification blocked the milestone (its siblings cascaded to failed),
but the visibility net `_record_redundant_clarification` only fired on the
URL/path detector — a Stripe id is not a route — so it was stamped a plain
`planner_needs_clarification` (a legitimate state that writes NO failure_cause)
→ INVISIBLE to SISA. This adds a SEPARATE deterministic detector for the
pasted-identifier shape so the class is surfaced.

RED before the fix: `clarification_asks_pasted_identifier` /
`clarification_is_redundant_ask` don't exist (ImportError); the old
`clarification_redundant` returns False on the d322 strings (documents the gap).
GREEN after: the new detector returns True on d322 and the combined predicate
catches both the URL and pasted-identifier shapes, while staying False on the
grounded / behavior / snake_case / kind-mismatch false-positive shapes.

Pure + I/O-free — loaded by file path so the module's zero heavy deps aren't
shadowed by the `v2` package __init__ chain (runtime `X | None` unions won't
import under Python 3.9), mirroring test_clarification_guard_grounded_fp.py.
"""
import importlib.util
import os

_GUARD_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "v2", "agents", "clarification_guard.py",
)
_spec = importlib.util.spec_from_file_location("clarification_guard", _GUARD_PATH)
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
clarification_redundant = _mod.clarification_redundant
clarification_asks_pasted_identifier = _mod.clarification_asks_pasted_identifier
clarification_is_redundant_ask = _mod.clarification_is_redundant_ask


# ── The real d322 incident ───────────────────────────────────────────────────
_D322_Q = (
    "Please provide (1) the six actual Stripe Price IDs for the Launch, "
    "Professional, and Advanced packages at both monthly and annual billing, "
    "and (2) confirm the upgrade/downgrade timing."
)
_D322_REQUEST = (
    "أعد بناء هذا الطلب من جديد كاملاً: عند الاشتراك في أكمي ...\n"
    "1- باقة الانطلاقة الاشتراك الشهري price_1ToNnlIfMTT8xZWJam6IogTO\n"
    "باقة الانطلاقة الاشتراك السنوي price_1ToNo5IfMTT8xZWJNbv3O4eG\n"
    "الباقة الاحترافية الاشتراك الشهري price_1ToNoeIfMTT8xZWJXhjhNrOd\n"
    "2- at the end of the current Stripe billing period"
)


def test_d322_pasted_price_ids_is_redundant():
    assert clarification_asks_pasted_identifier(_D322_Q, _D322_REQUEST) is True


def test_d322_old_url_detector_misses_it_documents_the_gap():
    # The pre-fix visibility net keyed only on URL/path identity → blind here.
    assert clarification_redundant(_D322_Q, _D322_REQUEST) is False


def test_d322_combined_predicate_catches_it():
    assert clarification_is_redundant_ask(_D322_Q, _D322_REQUEST) is True


def test_combined_still_catches_the_url_identity_shape():
    # The combined predicate must not regress the original URL class.
    q = "What is the full endpoint / route the button calls?"
    a = "The button hits /api/certificates/26228/downloadRequest and 404s."
    assert clarification_is_redundant_ask(q, a) is True


# ── Stripe key families the naive form would have missed (fable finding) ──────
def test_two_segment_stripe_secret_key_is_redundant():
    q = "Please provide the Stripe API key."
    a = "our backend uses sk_live_51NabcDEF1234567890xyz"
    assert clarification_asks_pasted_identifier(q, a) is True


def test_uuid_generic_identifier_ask_is_redundant():
    q = "Please provide the identifier."
    a = "the record id is 550e8400-e29b-41d4-a716-446655440000"
    assert clarification_asks_pasted_identifier(q, a) is True


# ── False positives that MUST stay False (this file's precision doctrine) ─────
def test_snake_case_code_tokens_are_not_identifiers():
    # No digit in the body → ordinary pasted code, not an id.
    q = "please provide the ids"
    a = "we call api_gateway and sub_categories in prod_backend"
    assert clarification_asks_pasted_identifier(q, a) is False


def test_kind_mismatch_is_not_redundant():
    # Asks for a PRICE id; the request only pasted a CUSTOMER id → genuine ask.
    q = "Which price ID should the new plan use?"
    a = "the bug happens for customer cus_ABC1234567 at checkout"
    assert clarification_asks_pasted_identifier(q, a) is False


def test_behavior_question_with_pasted_token_is_not_redundant():
    q = "Should upgrades take effect immediately or at the end of the period?"
    assert clarification_asks_pasted_identifier(q, _D322_REQUEST) is False


def test_value_noun_is_not_an_identifier_ask():
    q = "please provide the exact value for the default discount"
    assert clarification_asks_pasted_identifier(q, _D322_REQUEST) is False


def test_asks_for_id_but_none_pasted_is_not_redundant():
    q = "please provide the price ids"
    a = "just fix the checkout flow"
    assert clarification_asks_pasted_identifier(q, a) is False


def test_grounded_arabic_url_question_is_not_redundant():
    # A grounded repro-example/link ask with no pasted structured token.
    q = "هل تقصد صفحة اختيار كورسات الباقة؟ من فضلك زودنا بمثال أو رابط"
    a = "sync https://v1.example-academy.test/v1/bundle-status orderId=136758"
    assert clarification_asks_pasted_identifier(q, a) is False


def test_empty_inputs_are_safe():
    assert clarification_asks_pasted_identifier("", _D322_REQUEST) is False
    assert clarification_asks_pasted_identifier(_D322_Q, "") is False
    assert clarification_is_redundant_ask("", "") is False
