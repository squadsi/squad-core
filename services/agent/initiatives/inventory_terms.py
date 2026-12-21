"""initiatives/inventory_terms.py — capability query library (R4.2). Pure.

Turns a project's charter (name, goal, scope in/out) into a QUERY PLAN for the
inventory sweep:

  * sql_terms     coarse case-insensitive substrings for the atlas prefilter
                  (ILIKE ANY over name / file_path / signature / body_snippet
                  and file attrs = http calls). Cheap, recall-oriented.
  * strong_rx     precise regex a candidate group must hit (in path, symbols,
                  evidence lines or provider terms) to be kept — precision.
  * provider_rx   provider / SDK names → per-item provider label.
  * question      the Jev relevance question (inventory_relevance).

Sources, merged in order: a DOMAIN PACK matched on the charter text (payments
is the first pack — the pilot's term list, PILOT-PAYMENTS-INVENTORY.md §2),
the charter's own words, and optional LLM-expanded synonyms (weak: they widen
the prefilter but can never on their own make an item "strong").
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable

# ── domain packs ──────────────────────────────────────────────────────────

# provider label -> regex (word-ish boundaries; matched case-insensitively)
PAYMENT_PROVIDERS: dict[str, str] = {
    "stripe": r"stripe",
    "paypal": r"paypal|braintree",
    "tamara": r"tamara",
    "tabby": r"tabby",
    "paymob": r"paymob|accept\.paymob",
    "tap": r"tap\.company|gotap|tap_?payments?|tappayment|\btap(?:gateway|_gateway|\s+gateway)\b|\bACA_DEF_Tap\b",
    "paytabs": r"paytabs",
    "hyperpay": r"hyperpay|hyper_pay|oppwa",
    "moyasar": r"moyasar",
    "checkout_com": r"checkout\.com|checkout[-_]com\b|\bckotech|frames\.checkout",
    "myfatoorah": r"myfatoorah",
    "geidea": r"geidea",
    "fawry": r"fawry",
    "credimax": r"credimax",
    "revenuecat": r"revenuecat|revenucate",
    "apple_pay": r"apple.?pay|applepay",
    "google_pay": r"google.?pay|googlepay",
    "stc_pay": r"stc.?pay",
    "mada": r"\bmada\b",
    "razorpay": r"razorpay",
    "adyen": r"adyen",
    "payfort": r"payfort|amazon.?payment.?services",
    "urway": r"urway",
}

# NOT bare "subscription" (rxjs Subscription in every Angular file) and NOT
# "transaction" (DB transactions) — both drown the signal.
PAYMENT_CORE = (r"payments?|checkout|invoices?|refunds?|gateway|billing|payouts?|"
                r"webhook|subscription.?(?:checkout|payment|plan|billing|renew|fee)|"
                r"wallet|purchase|\bcharges?\b|payment.?intent|card.?form|"
                r"pay.?request|\bpay\b|\bpaid\b")
PAYMENT_WEAK = r"coupons?|\borders?\b|_orders?\b|orders?_|pricing|\bcart\b"

PAYMENT_QUESTION = (
    "Is it TRUE that this code item is part of the product's ONLINE PAYMENT "
    "capability (payment gateway/provider integration, checkout or pay flow, "
    "payment webhooks/callbacks, refunds, payment-gateway settings/credentials, "
    "subscription billing, or order/invoice/payment records created by payments)? "
    "Course prices, coupons alone, generic order lists, CSS 'stripes', UI tables, "
    "error-code constants and marketing text are NOT payment logic.")

# Phase 2b second opinion — asked ONLY for items in the 0.5-0.85 band: what is
# the item's MAIN purpose? (a Jev CHOICE). A confident (>= ROLE_VETO_CONF) pick
# of a veto category pulls the item under the threshold. The categories are
# general software roles (the recurring false-positive FAMILIES of the 2a eval:
# reporting that reads payment totals, affiliate payouts, marketing/page
# builders, e-mail logs), not the eval's file names; tests of payment code are
# NOT vetoed (they belong to the capability's code).
PAYMENT_ROLE_CRITERIA = {
    "payment_processing": "takes or confirms payments, talks to a payment provider/gateway, "
                          "payment webhooks/callbacks, refunds, subscription billing, gateway "
                          "settings/credentials",
    "payment_ui": "checkout, cart or payment screens/components/services the customer uses to pay",
    "payment_records": "order, invoice, payment or subscription records/models/DTOs created by "
                       "purchases",
    "reporting": "reports, statistics, dashboards or analytics that read payment amounts",
    "affiliate": "affiliate/referral commissions or payouts",
    "marketing_builder": "marketing funnels, landing pages, page/site builders or templates",
    "notifications": "e-mail/SMS/notification sending or logs",
    "auth_profile": "login, authentication, users or profiles",
    "test_mock": "tests, mocks, fakes or dev tooling",
    "other": "something else",
}
PAYMENT_ROLE_VETO = ("reporting", "affiliate", "marketing_builder", "notifications", "auth_profile")
ROLE_QUESTION = "What is this code item's MAIN purpose?"
ROLE_VETO_CONF = 0.7

PACKS: dict[str, dict[str, Any]] = {
    "payments": {
        "triggers": r"pay|checkout|stripe|tamara|tabby|paypal|billing|invoice|refund|"
                    r"gateway|subscription|دفع|الدفع|مدفوع|فاتور|اشتراك|بوابة|تمارا|سترايب",
        "providers": PAYMENT_PROVIDERS,
        "strong": PAYMENT_CORE,
        "weak": PAYMENT_WEAK,
        # literal substrings (LIKE wildcards are escaped by the reader); "pay"
        # alone is NOT a term — it would match every "display"/"payload".
        "sql": ("payment", "checkout", "stripe", "tamara", "tabby", "paypal", "braintree",
                "paymob", "paytabs", "hyperpay", "oppwa", "moyasar", "checkout.com",
                "ckotech", "myfatoorah", "geidea", "fawry", "credimax", "revenuecat",
                "revenucate", "gotap", "tap.company", "tappayment", "def_tap", "tapgateway",
                "applepay", "apple_pay", "apple-pay", "googlepay", "google-pay", "stcpay",
                "stc_pay", "razorpay", "adyen", "payfort", "urway",
                "invoice", "refund", "billing", "webhook", "subscriptioncheckout",
                "subscription-checkout", "subscription_checkout", "gateway", "payout",
                "wallet", "purchase"),
        "question": PAYMENT_QUESTION,
        "role_criteria": PAYMENT_ROLE_CRITERIA,
        "role_veto": PAYMENT_ROLE_VETO,
        "label_en": "online payments",
        "label_ar": "الدفع الإلكتروني",
    },
}

# never candidates (vendored / generated / styling / translations)
EXCLUDE_RX = re.compile(
    r"(?:^|/)(?:node_modules|dist|build|bin|obj|vendor|wwwroot/lib|\.angular|coverage)/"
    r"|\.min\.(?:js|css)$|/assets/i18n/|\.(?:scss|sass|less|css|svg|png|jpe?g|gif|ico|"
    r"woff2?|ttf|map|lock)$|package-lock\.json$|yarn\.lock$", re.I)

_STOP = {
    "the", "and", "for", "with", "that", "this", "from", "into", "our", "your", "their",
    "existing", "current", "project", "feature", "system", "support", "make", "build",
    "should", "would", "will", "can", "all", "any", "new", "add", "use", "using", "able",
    "users", "user", "customers", "customer", "app", "apps", "code", "work", "working",
    "want", "need", "needs", "have", "has", "more", "less", "also", "only", "each",
    "في", "من", "على", "الى", "إلى", "عن", "مع", "بدنا", "بدي", "كل", "هاد", "هيدا",
}
_WORD = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{2,}")


@dataclass
class QueryPlan:
    capability: str
    pack: str = ""
    sql_terms: list[str] = field(default_factory=list)
    strong_rx: str = ""
    weak_rx: str = ""
    providers: dict[str, str] = field(default_factory=dict)
    question: str = ""
    label_en: str = ""
    label_ar: str = ""
    charter_terms: list[str] = field(default_factory=list)
    llm_terms: list[str] = field(default_factory=list)
    exclusions: list[str] = field(default_factory=list)
    goal: str = ""
    scope_in: list[str] = field(default_factory=list)
    role_criteria: dict[str, str] = field(default_factory=dict)
    role_veto: tuple = ()

    def to_json(self) -> dict:
        return {"capability": self.capability, "pack": self.pack,
                "sql_terms": self.sql_terms, "charter_terms": self.charter_terms,
                "llm_terms": self.llm_terms, "providers": sorted(self.providers),
                "exclusions": self.exclusions[:20], "goal": self.goal[:300],
                "scope_in": self.scope_in[:10]}

    def charter_context(self) -> str:
        """Charter lines for the Jev state (Phase 2b): what the OWNER said the
        project is — goal, in scope, out of scope."""
        parts = []
        if self.goal:
            parts.append(f"project goal: {self.goal[:300]}")
        if self.scope_in:
            parts.append("in scope: " + "; ".join(self.scope_in[:8])[:500])
        if self.exclusions:
            parts.append("out of scope: " + "; ".join(self.exclusions[:8])[:400])
        return "\n".join(parts)

    # compiled regexes (cached on first use)
    def _rx(self, name: str, src: str):
        cache = self.__dict__.setdefault("_rx_cache", {})
        if name not in cache:
            cache[name] = re.compile(src, re.I) if src else None
        return cache[name]

    def strong(self):
        return self._rx("strong", self.strong_rx)

    def weak(self):
        return self._rx("weak", self.weak_rx)

    def provider_rx(self):
        if not self.providers:
            return None
        return self._rx("prov", "|".join(f"(?P<{k}>{v})" for k, v in self.providers.items()))

    def providers_in(self, text: str) -> set[str]:
        rx = self.provider_rx()
        if rx is None or not text:
            return set()
        return {m.lastgroup for m in rx.finditer(text) if m.lastgroup}


def _charter_text(charter: dict, name: str = "", goal: str = "") -> str:
    parts = [name or "", goal or "", str((charter or {}).get("goal") or "")]
    for k in ("scope_in", "decisions"):
        v = (charter or {}).get(k) or []
        parts.extend(str(x.get("text") if isinstance(x, dict) else x) for x in v)
    return " \n".join(p for p in parts if p)


def charter_words(text: str, limit: int = 15) -> list[str]:
    """Distinct latin words (>= 4 chars, not stopwords) of the charter text."""
    out: list[str] = []
    for w in _WORD.findall(text or ""):
        lw = w.lower().strip(".-_")
        if len(lw) < 4 or lw in _STOP or lw.isdigit() or lw in out:
            continue
        out.append(lw)
        if len(out) >= limit:
            break
    return out


def clean_llm_terms(terms: Iterable[Any], limit: int = 15) -> list[str]:
    """LLM synonyms → safe prefilter terms: latin, 4..40 chars, no wildcards."""
    out: list[str] = []
    for t in terms or []:
        s = str(t or "").strip().lower()
        if not (4 <= len(s) <= 40) or not re.fullmatch(r"[a-z][a-z0-9 ._-]*", s):
            continue
        if s in _STOP or s in out:
            continue
        out.append(s)
        if len(out) >= limit:
            break
    return out


def pick_pack(text: str) -> str:
    for key, pack in PACKS.items():
        if re.search(pack["triggers"], text or "", re.I):
            return key
    return ""


def build_plan(*, name: str, goal: str = "", charter: dict | None = None,
               llm_terms: Iterable[str] = (), max_sql_terms: int = 40) -> QueryPlan:
    """Charter → QueryPlan. Deterministic for a given input."""
    charter = charter or {}
    text = _charter_text(charter, name, goal)
    pack_key = pick_pack(text)
    pack = PACKS.get(pack_key) or {}
    cw = charter_words(text)
    lt = clean_llm_terms(llm_terms)
    sql: list[str] = []
    for t in list(pack.get("sql") or ()) + cw + lt:
        t = t.strip().lower()
        if t and t not in sql:
            sql.append(t)
    sql = sql[:max_sql_terms]
    strong_parts = [p for p in (pack.get("strong"),) if p]
    if not pack:  # generic capability: the charter's own words are the strong signal
        strong_parts += [re.escape(w) for w in cw]
    provs = dict(pack.get("providers") or {})
    if provs:
        strong_parts.append("|".join(provs.values()))
    label = (name or goal or "this capability").strip()[:80]
    question = pack.get("question") or (
        f"Is it TRUE that this code item is part of the product's '{label}' capability "
        f"(goal: {(goal or charter.get('goal') or label)[:300]})? Generic helpers, UI "
        f"styling, translations and unrelated features are NOT part of it.")
    excl = [str(x.get("text") if isinstance(x, dict) else x)[:120]
            for x in (charter.get("scope_out") or [])][:10]
    if excl:
        question += " Explicitly OUT of scope: " + "; ".join(excl) + "."
    scope_in = [str(x.get("text") if isinstance(x, dict) else x)[:120]
                for x in (charter.get("scope_in") or [])][:10]
    return QueryPlan(capability=label, pack=pack_key, sql_terms=sql,
                     strong_rx="|".join(f"(?:{p})" for p in strong_parts if p),
                     weak_rx=pack.get("weak") or "", providers=provs, question=question,
                     label_en=pack.get("label_en") or label,
                     label_ar=pack.get("label_ar") or label,
                     charter_terms=cw, llm_terms=lt, exclusions=excl,
                     goal=str(goal or charter.get("goal") or "")[:300], scope_in=scope_in,
                     role_criteria=dict(pack.get("role_criteria") or {}),
                     role_veto=tuple(pack.get("role_veto") or ()))


# ── item role (deterministic, path/kind based) ────────────────────────────

ROLES = ("integration", "webhook", "checkout_ui", "admin_config", "data_model",
         "reporting", "test", "migration", "config", "docs", "other")


def role_for(file_path: str, kinds: Iterable[str], names: Iterable[str] = ()) -> str:
    fp = (file_path or "").lower()
    ks = set(kinds or ())
    nm = " ".join(names or ()).lower()
    if re.search(r"(?:^|/)(?:tests?|__tests__|spec)/|\.spec\.|\.test\.|tests?\.(?:cs|py)$|"
                 r"test_[^/]*\.py$|\.tests/", fp):
        return "test"
    if re.search(r"\.(?:md|txt|rst|adoc)$", fp):
        return "docs"
    if "/migrations/" in fp or re.search(r"(?:^|/)\d{8,}_[^/]+\.(?:cs|py)$", fp):
        return "migration"
    if "webhook" in fp or "webhook" in nm or "callback" in nm:
        return "webhook"
    if ks & {"env_var", "config"} or re.search(r"appsettings|settings\.py$|\.env\.|config", fp):
        return "config"
    if re.search(r"report|statistic|analytics|dashboard", fp):
        return "reporting"
    if re.search(r"/models?/|/entities/|/dtos?/|datacontext|\.model\.ts$|models\.py$", fp) \
            or ks == {"db_table"}:
        return "data_model"
    if re.search(r"settings|gateway.?(?:config|setting)|admin", fp):
        return "admin_config"
    if re.search(r"\.(?:html|tsx|jsx|vue)$|\.component\.ts$|/views?/|/pages?/|/components?/", fp):
        return "checkout_ui"
    if ks & {"endpoint"} or re.search(r"service|gateway|client|controller|handler|command", fp):
        return "integration"
    return "other"
