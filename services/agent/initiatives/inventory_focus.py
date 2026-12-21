"""initiatives/inventory_focus.py — a REAL inventory review: the items that
matter get an explicit decision each; a bulk accept that was too fast to be a
review is marked 'unreviewed' and shown again later.

Owner audit 2026-10-29 (Acme Funnels, forensics §1.1): the inventory
summary said "370 relevant items, 308 need your confirmation"; the owner
answered «done» 9 s later and the whole list became the project's code. No
item was ever looked at, and the plan then rebuilt what those items were.

  * At the start of the walk (after the summary) Squad shows the ~10 items most
    relevant to the request, each with its PLANNED USE — ♻️ reuse it, ➕ extend
    it, ⛔ avoid it (dead code, or the owner's decision) — and needs an explicit
    decision per item (numbers: «1 نطوّر، 2 نستعمل، 3-5 موافق»). 'done', 'next'
    or a bare «موافق» never skip it; corrections.finish refuses to close the
    review while one is undecided (chat, command, API, guide button).
  * The decisions are binding for the plan: the plan prompt carries them, and
    a plan step that changes an item the owner said to AVOID fails validation.
  * More than 50 items accepted in under 30 s from the start of the review →
    the acceptance is recorded as 'unreviewed' (charter_json
    inventory_unreviewed + the finish decision body) and surfaced later: on the
    plan card and in the plan prompt (treat those items as unconfirmed).

Owner 2026-10-31 (Alex, live — "unclear, not understandable, cannot move on"):
the card was a raw numbered list of 10 FILE PATHS in English, with ⏭️ Next /
✅ Finish that only re-showed it ("nothing is accepted in bulk"). Now:

  * the key items are shown GROUPED BY PRODUCT CAPABILITY (Stripe / PayPal /
    upsell / the shared payments core …, at most MAX_GROUPS lines) in the
    user's language; file paths only behind 🔎 details (details());
  * ONE primary action — «✅ اعتمد توصيات Squad للكل» (typed «اعتمد», «ok all»,
    «موافق» work too) — plus «✏️ غيّر واحد» («2 نتجنّب» = group 2) and «❓ سؤال»;
  * finishing is ALWAYS allowed: an undecided item takes Squad's
    recommendation (accept_rest / finish_gate), recorded as such
    (explicit=False, default=True) and said plainly on the card;
  * the card says what happens next (the plan, approved by the owner first).

Everything except record() is PURE.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Optional

from observability.logging import get_logger

log = get_logger(__name__)

TOP_N = 10
BULK_ITEMS = 50
BULK_SECONDS = 30
USES = ("reuse", "extend", "avoid")
_LOW_ROLES = frozenset(("test", "docs", "doc", "config", "build", "other", "infra"))
_USE_LABEL = {"reuse": ("♻️ reuse it", "♻️ نستعمله"), "extend": ("➕ extend it", "➕ نطوّره"),
              "avoid": ("⛔ avoid it", "⛔ نتجنّبه")}
_USE_RX = (
    ("extend", re.compile(r"(\bextend\w*|➕|نطو[ّ]?ر|نوس[ّ]?ع|وس[ّ]?ع|طو[ّ]?ر|نكم[ّ]?ل عليه)", re.I)),
    ("avoid", re.compile(r"(\bavoid\w*|\bskip\b|\bdon'?t (touch|use)|⛔|نتجن[ّ]?ب|تجن[ّ]?ب|"
                         r"ما نلمس|لا تلمس|بلاه|ما بدنا)", re.I)),
    ("reuse", re.compile(r"(\breuse\w*|\buse\b|♻️|نستعمل|نستخدم|استعمل|منستعمل)", re.I)),
    ("accept", re.compile(r"(\b(ok|okay|yes|agree[d]?|accept\w*|as proposed)\b|✅|موافق|تمام|"
                          r"ماشي|صح|متل ما هو|مثل ما هو)", re.I)),
)
_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")


def _t(lang: str, en: str, ar: str) -> str:
    return ar if (lang or "en").startswith("ar") else en


def planned_use(item: dict, cap: Optional[dict] = None) -> str:
    """The proposed use of one inventory item. PURE."""
    if item.get("health") == "dead":
        return "avoid"
    repos = {x.lower() for x in (cap or {}).get("repos") or []}
    if cap and cap.get("choice") in ("reuse", "extend") and \
            str(item.get("repo_title") or item.get("repo") or "").lower() in repos:
        return cap["choice"]
    return "reuse"


def top_items(report: dict, *, cap: Optional[dict] = None, n: int = TOP_N) -> list:
    """The ~n items most relevant to the request (code before tests / docs /
    config; one entry per file). PURE."""
    thr = float((report.get("summary") or {}).get("threshold") or 0.5)
    items = [i for i in report.get("items") or []
             if i.get("key") and float(i.get("relevance") or 0) >= thr
             and i.get("status") != "excluded" and not i.get("excluded")]
    main = [i for i in items if (i.get("role") or "") not in _LOW_ROLES]
    pool = main if len(main) >= n else main + [i for i in items if i not in main]
    pool.sort(key=lambda i: (-float(i.get("relevance") or 0), i.get("repo") or "",
                             i.get("file") or ""))
    out, seen = [], set()
    for it in pool:
        k = (it.get("repo"), it.get("file"))
        if k in seen:
            continue
        seen.add(k)
        out.append({"n": len(out) + 1, "key": it["key"], "file": it.get("file") or "",
                    "repo": it.get("repo") or "", "repo_title": it.get("repo_title") or "",
                    "role": it.get("role") or "", "health": it.get("health") or "",
                    "relevance": it.get("relevance"), "proposed": planned_use(it, cap)})
        if len(out) >= n:
            break
    return out


def new_focus(report: dict, *, cap: Optional[dict] = None) -> dict:
    from initiatives.kickoff_state import now_iso  # noqa: PLC0415
    return {"items": top_items(report, cap=cap), "decisions": {}, "at": now_iso(),
            "total": _relevant_total(report)}


def attach(state: dict, report: dict, *, cap: Optional[dict] = None) -> dict:
    """A fresh review walk gets the focus topic right after the summary. PURE."""
    if state.get("focus") is None:
        state["focus"] = new_focus(report, cap=cap)
    topics = state.setdefault("topics", [{"kind": "summary"}])
    if state["focus"]["items"] and not any(t.get("kind") == "focus" for t in topics):
        topics.insert(1 if topics and topics[0].get("kind") == "summary" else 0, {"kind": "focus"})
    return state


def undecided(focus: Optional[dict]) -> list:
    f = focus or {}
    dec = f.get("decisions") or {}
    return [it["n"] for it in f.get("items") or [] if str(it["n"]) not in dec]


def _numbers(seg: str, max_n: int) -> list:
    out = []
    for a, b in re.findall(r"(\d{1,2})\s*(?:-|–|إلى|الى|to)\s*(\d{1,2})", seg):
        lo, hi = sorted((int(a), int(b)))
        out += list(range(lo, hi + 1))
    seg2 = re.sub(r"(\d{1,2})\s*(?:-|–|إلى|الى|to)\s*(\d{1,2})", " ", seg)
    out += [int(x) for x in re.findall(r"\d{1,2}", seg2)]
    return [x for x in dict.fromkeys(out) if 1 <= x <= max_n]


def parse(text: str, max_n: int) -> dict:
    """«1 نطوّر، 2 نستعمل، 3-5 موافق» → {1: extend, 2: reuse, 3: accept, …}.
    A verb without item numbers is NOT a decision (no bulk). PURE."""
    t = (text or "").translate(_AR_DIGITS)
    out: dict = {}
    for seg in re.split(r"[,،؛;\n]|\s+و(?=\s*\d)|\band\b(?=\s*\d)", t):
        nums = _numbers(seg, max_n)
        if not nums:
            continue
        use = next((u for u, rx in _USE_RX if rx.search(seg)), "")
        if not use:
            continue
        for n in nums:
            out[n] = use
    return out


def apply(focus: dict, parsed: dict, *, user_id: str = "") -> list:
    """Record the explicit decisions; 'accept' = the proposed use. Returns the
    numbers decided now. PURE (mutates focus)."""
    by_n = {it["n"]: it for it in focus.get("items") or []}
    dec = focus.setdefault("decisions", {})
    done = []
    for n, use in parsed.items():
        it = by_n.get(int(n))
        if not it:
            continue
        dec[str(it["n"])] = {"use": it["proposed"] if use == "accept" else use,
                             "by": user_id, "explicit": True}
        done.append(int(n))
    return done


MAX_GROUPS = 5
_FAMILY = {"pay": ("Payments", "الدفع", "💳"), "funnel": ("Funnels", "الفانلز", "🧭"),
           "": ("", "", "🧩")}
# (key, rx on the lower-cased file name / path, label en, label ar, family) — first match wins;
# the file NAME is tried before its folders (paypal.component.ts in payment/ = PayPal)
_SUBS = (
    ("stripe", r"stripe", "Stripe", "Stripe", "pay"),
    ("paypal", r"paypal", "PayPal", "PayPal", "pay"),
    ("tamara", r"tamara", "Tamara", "Tamara", "pay"),
    ("tabby", r"tabby", "Tabby", "Tabby", "pay"),
    ("apple_pay", r"apple_?pay", "Apple Pay", "Apple Pay", "pay"),
    ("google_pay", r"google_?pay", "Google Pay", "Google Pay", "pay"),
    ("paymob", r"paymob", "Paymob", "Paymob", "pay"),
    ("paytabs", r"paytabs", "PayTabs", "PayTabs", "pay"),
    ("hyperpay", r"hyperpay", "HyperPay", "HyperPay", "pay"),
    ("moyasar", r"moyasar", "Moyasar", "Moyasar", "pay"),
    ("myfatoorah", r"fatoorah", "MyFatoorah", "MyFatoorah", "pay"),
    ("credimax", r"credimax", "Credimax", "Credimax", "pay"),
    ("checkout_com", r"checkoutcom|checkout\.com", "Checkout.com", "Checkout.com", "pay"),
    ("revenuecat", r"revenuecat", "RevenueCat", "RevenueCat", "pay"),
    ("upsell", r"upsell|downsell|order_?bump|one_?click", "Upsell / order bump",
     "البيع الإضافي (Upsell)", "pay"),
    ("subscription", r"subscri", "Subscriptions", "الاشتراكات", "pay"),
    ("coupon", r"coupon|discount|promo", "Coupons & discounts", "الكوبونات والخصومات", "pay"),
    ("invoice", r"invoice|receipt", "Invoices & receipts", "الفواتير والإيصالات", "pay"),
    ("checkout", r"checkout", "Checkout pages", "صفحات الدفع", "pay"),
    ("payment", r"payment|gateway|billing|transaction|\bpay", "Shared payments core",
     "أساس الدفع المشترك", "pay"),
    ("funnel", r"funnel", "Funnels", "الفانلز", "funnel"),
    ("auth", r"auth|login|signin|signup|register|password", "Login & accounts",
     "الدخول والحسابات", ""),
    ("email", r"e?mail|smtp|newsletter", "Email", "الإيميل", ""),
    ("course", r"course|lesson|lecture|enrol", "Courses", "الكورسات", ""),
    ("analytics", r"analytic|report|statistic|dashboard", "Reports & analytics",
     "التقارير والإحصائيات", ""),
)
_SUB_RX = tuple((k, re.compile(rx, re.I), en, ar, fam) for k, rx, en, ar, fam in _SUBS)
_ROLE_WORDS = {"webhook": ("incoming payment notifications", "إشعارات دفع واردة"),
               "integration": ("connection to an outside service", "ربط مع خدمة برّا"),
               "checkout_ui": ("screens", "شاشات"), "admin_config": ("admin & settings",
                                                              "إدارة وإعدادات"),
               "data_model": ("data & tables", "بيانات وجداول"), "reporting": ("reports",
                                                                               "تقارير"),
               "service": ("business logic", "منطق العمل"), "api": ("API", "واجهة API")}
_PAY_ROLES = ("webhook", "integration", "checkout_ui")
_USE_PLAIN = {"reuse": ("♻️ use it as it is", "♻️ نستعمله متل ما هو"),
              "extend": ("➕ build on it (change it in place)", "➕ نطوّره (نعدّل عليه بمكانه)"),
              "avoid": ("⛔ don't touch it", "⛔ ما نلمسه")}
_RLM = "\u200f"
_KEYCAP = ("1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣")
ACCEPT_ALL_RX = re.compile(
    r"^\s*✅?\s*(اعتمد(ها|هم|ه)?|اعتمد(\s+(ال)?كل|\s+للكل|\s+الجميع)|"
    r"اعتمد\s+توصيات\s+squad(\s+للكل)?|اعتمد\s+التوصيات(\s+للكل)?|موافق|موافق\s+(ع|على|عال|عل)\s*ال?كل|"
    r"موافق\s+عالكل|تمام|كل[هو]?\s*تمام|كلهم\s+تمام|تمام\s+للكل|ماشي|يلا|"
    r"ok|okay|ok\s+all|all\s+ok|okay\s+all|ok\s+to\s+all|yes(\s+to)?\s+all|yes|accept\s+all|"
    r"approve(\s+all)?|accept(\s+squad'?s)?\s+recommendations?(\s+for\s+all)?|looks\s+good|lgtm)"
    r"\s*[.!؟?]*\s*$", re.I)


def is_accept_all(text: str) -> bool:
    """«اعتمد» / «اعتمد توصيات Squad للكل» / «ok all» / «موافق» → accept Squad's
    recommendation for every undecided key item. PURE."""
    return bool(ACCEPT_ALL_RX.match((text or "").strip()))


def _sub_of(it: dict) -> tuple:
    path = str(it.get("file") or "").lower()
    name = path.rsplit("/", 1)[-1]
    for target in (name, path):
        for k, rx, en, ar, fam in _SUB_RX:
            if rx.search(target):
                return k, en, ar, fam
    role = str(it.get("role") or "other")
    en, ar = _ROLE_WORDS.get(role, ("other related code", "كود تاني إله علاقة"))
    return "role:" + role, en[:1].upper() + en[1:], ar, ""


def short_repos(items: list) -> dict:
    """{'Acme Backend V1': 'Backend V1', …}: the words every repo title
    shares at the start (the company name) are dropped. PURE."""
    titles = sorted({str(i.get("repo_title") or i.get("repo") or "") for i in items} - {""})
    if len(titles) < 2:
        return {x: x for x in titles}
    split = [x.split() for x in titles]
    k = 0
    while all(len(w) > k + 1 for w in split) and len({w[k].lower() for w in split}) == 1:
        k += 1
    return {x: " ".join(w[k:]) for x, w in zip(titles, split)}


def groups(focus: Optional[dict]) -> list:
    """The key items grouped by product capability (≤ MAX_GROUPS, in the order
    of their most relevant item). PURE. [{g, key, en, ar, family, items: [n],
    repos: [short], roles: {role: count}}]"""
    items = list((focus or {}).get("items") or [])
    short = short_repos(items)
    by: dict = {}
    for it in items:
        k, en, ar, fam = _sub_of(it)
        g = by.setdefault(k, {"key": k, "en": en, "ar": ar, "family": fam, "items": [],
                              "repos": [], "roles": {}})
        g["items"].append(it["n"])
        rp = short.get(str(it.get("repo_title") or it.get("repo") or ""), "")
        if rp and rp not in g["repos"]:
            g["repos"].append(rp)
        r = str(it.get("role") or "other")
        g["roles"][r] = g["roles"].get(r, 0) + 1
    # a file named only by its role (no capability word) inside a payments inventory
    # belongs with the shared payments core, not on a line of its own
    if any(g["family"] == "pay" for g in by.values()):
        for k in [k for k in by if k.startswith("role:") and k[5:] in _PAY_ROLES]:
            g = by.pop(k)
            core = by.setdefault("payment", {"key": "payment", "en": "Shared payments core",
                                             "ar": "أساس الدفع المشترك", "family": "pay",
                                             "items": [], "repos": [], "roles": {}})
            core["items"] = sorted(core["items"] + g["items"])
            core["repos"] += [r for r in g["repos"] if r not in core["repos"]]
            for r, c in g["roles"].items():
                core["roles"][r] = core["roles"].get(r, 0) + c
    out = list(by.values())
    if len(out) > MAX_GROUPS:     # the smallest ones become ONE "other parts" line
        keep = sorted(out, key=lambda g: (-len(g["items"]), min(g["items"])))[:MAX_GROUPS - 1]
        rest = [g for g in out if g not in keep]
        other = {"key": "other", "en": "Other related parts", "ar": "أجزاء تانية إلها علاقة",
                 "family": "", "items": sorted(n for g in rest for n in g["items"]),
                 "repos": list(dict.fromkeys(r for g in rest for r in g["repos"])), "roles": {}}
        out = keep + [other]
    out.sort(key=lambda g: min(g["items"]))
    for i, g in enumerate(out, 1):
        g["g"] = i
    return out


def _uses(focus: dict, g: dict) -> dict:
    """{use: [repo short names]} for a group: the owner's decision where given,
    else Squad's recommendation. PURE."""
    by_n = {it["n"]: it for it in focus.get("items") or []}
    dec = focus.get("decisions") or {}
    short = short_repos(list(by_n.values()))
    out: dict = {}
    for n in g["items"]:
        it = by_n[n]
        use = (dec.get(str(n)) or {}).get("use") or it["proposed"]
        rp = short.get(str(it.get("repo_title") or it.get("repo") or ""), "")
        lst = out.setdefault(use, [])
        if rp and rp not in lst:
            lst.append(rp)
    return out


def _group_state(focus: dict, g: dict) -> str:
    """'owner' (every item explicitly decided by the owner) | 'default' (took
    Squad's recommendation at finish) | '' (still open). PURE."""
    dec = focus.get("decisions") or {}
    ds = [dec.get(str(n)) for n in g["items"]]
    if not all(ds):
        return ""
    return "default" if any((d or {}).get("default") for d in ds) else "owner"


def _join(xs: list, ar: bool) -> str:
    from chat import links  # noqa: PLC0415 — an RLM is never glued to a URL
    return links.guard(" + ".join(f"{_RLM}{x}{_RLM}" if ar else x for x in xs))


def render(focus: dict, lang: str, *, technical: bool = True, note: str = "",
           report: Optional[dict] = None) -> str:
    """The key-items card (2026-10-31): grouped by capability, plain words, the
    ONE next action and what happens after it. No file paths (details())."""
    ar = (lang or "en").startswith("ar")
    items = (focus or {}).get("items") or []
    gs = groups(focus)
    total = int((focus or {}).get("total") or 0) or _relevant_total(report)
    lines = [_t(lang, "🎯 *Last check before the plan: what already exists*",
                "🎯 *آخر خطوة قبل الخطة: مراجعة الموجود*")]
    fams: dict = {}
    for g in gs:
        if g["family"]:
            f = fams.setdefault(g["family"], {"subs": [], "repos": []})
            if g["key"] != "payment":     # the shared core is not a capability name
                f["subs"].append(g["ar" if ar else "en"])
            f["repos"] += [r for r in g["repos"] if r not in f["repos"]]
    for fam, f in fams.items():
        en, arl, icon = _FAMILY[fam]
        if not f["subs"]:
            continue
        lines.append(_t(lang, f"{icon} {en}: {_join(f['subs'], False)} — already in "
                              f"{_join(f['repos'], False)}.",
                        f"{icon} {arl}: {_join(f['subs'], True)} — موجود بـ{_join(f['repos'], True)}."))
    if total > len(items):
        lines.append(_t(lang, f"I found {total} existing parts related to your request; these "
                              f"are the {len(items)} that matter most, in {len(gs)} groups, each "
                              "with Squad's recommendation:",
                        f"لقيت {total} جزء موجود إله علاقة بطلبك؛ هدول أهم {len(items)}، "
                        f"مجمّعين بـ{len(gs)} مجموعات، ولكل وحدة توصية Squad:"))
    else:
        lines.append(_t(lang, f"The {len(items)} existing parts that matter most, in {len(gs)} "
                              "groups, each with Squad's recommendation:",
                        f"أهم {len(items)} أجزاء موجودة، مجمّعين بـ{len(gs)} مجموعات، ولكل وحدة "
                        "توصية Squad:"))
    lines.append("")
    for g in gs:
        fam_en, fam_ar, icon = _FAMILY[g["family"]]
        name = g["ar"] if ar else g["en"]
        if fam_en:
            name = f"{fam_ar if ar else fam_en} · {name}"
        roles = [(_ROLE_WORDS.get(r) or ("", ""))[1 if ar else 0] for r, _c in
                 sorted(g["roles"].items(), key=lambda kv: -kv[1])]
        roles = [r for r in roles if r][:2]
        what = (" — " + ("، " if ar else ", ").join(roles)) if roles else ""
        n = len(g["items"])
        cnt = _t(lang, f"{n} file{'s' if n != 1 else ''}", _ar_files(n))
        where = _t(lang, f"in {_join(g['repos'], False)}", f"بـ{_join(g['repos'], True)}")
        if roles and g["key"].startswith("role:"):
            what = ""
        key = _KEYCAP[g["g"] - 1] if g["g"] <= len(_KEYCAP) else f"{g['g']}."
        lines.append(f"{key} *{name}*{what} ({cnt}{'، ' if ar else ', '}{where})")
        uses = _uses(focus, g)
        st = _group_state(focus, g)
        mark = {"owner": _t(lang, "✅ Your decision", "✅ قرارك"),
                "default": _t(lang, "✅ Squad's recommendation (accepted)",
                              "✅ توصية Squad (معتمدة)")}.get(st) or \
            _t(lang, "💡 Squad recommends", "💡 توصية Squad")
        if len(uses) == 1:
            use = next(iter(uses))
            lines.append(f"     {mark}: {_USE_PLAIN[use][1 if ar else 0]}")
        else:
            parts = [f"{_USE_PLAIN[u][1 if ar else 0].split(' (')[0]} ({_join(r, ar)})"
                     for u, r in uses.items()]
            lines.append(f"     {mark}: " + " · ".join(parts))
    lines.append("")
    left = undecided(focus)
    if left:
        lines.append(_t(lang, "👉 Agree? Press «✅ Accept Squad's recommendations for all» (or "
                              "type «ok all»). Want something different for one group? «✏️ Change "
                              "one», or type e.g. «2 don't touch». Not sure? «❓ Question».",
                        "👉 موافق؟ اضغط «✅ اعتمد توصيات Squad للكل» (أو اكتب «اعتمد»). بدك شي "
                        "مختلف لمجموعة؟ «✏️ غيّر واحد» أو اكتب مثلاً «2 ما نلمسه». مش متأكد؟ "
                        "«❓ سؤال»."))
        lines.append(_t(lang, "ℹ️ Anything you don't change follows Squad's recommendation.",
                        "ℹ️ أي شي ما بتغيّره بيمشي على توصية Squad."))
    else:
        lines.append(_t(lang, "✅ Every group has a decision — press «✅ Accept» to continue.",
                        "✅ كل المجموعات إلها قرار — اضغط «✅ اعتمد» لنكمّل."))
    lines.append(_t(lang, "⏭️ After you accept, Squad closes this review and moves to the "
                          "*Plan*: it writes the build plan and sends it here for your approval "
                          "— no code changes before you approve it.",
                    "⏭️ بعد ما تعتمد، Squad بيسكّر مراجعة الموجود وبيكمّل لـ*الخطة*: بيكتب خطة "
                    "البناء وبيبعتلك ياها هون لتوافق عليها — ما في أي تعديل بالكود قبل موافقتك."))
    if note:
        lines.append(note)
    lines.append(_t(lang, "🔎 The exact files: «🔎 Show details».",
                    "🔎 الملفات بالتفصيل: «🔎 التفاصيل»."))
    return "\n".join(lines)


def _ar_files(n: int) -> str:
    return {1: "ملف واحد", 2: "ملفين"}.get(n) or (f"{n} ملفات" if n <= 10 else f"{n} ملف")


def _relevant_total(report: Optional[dict]) -> int:
    if not report:
        return 0
    thr = float((report.get("summary") or {}).get("threshold") or 0.5)
    return sum(1 for i in report.get("items") or [] if i.get("level", "file") == "file"
               and not i.get("excluded") and float(i.get("relevance") or 0) >= thr)


def details(focus: dict, lang: str) -> str:
    """🔎 the files behind every group (the only place paths are shown). PURE."""
    ar = (lang or "en").startswith("ar")
    by_n = {it["n"]: it for it in (focus or {}).get("items") or []}
    dec = (focus or {}).get("decisions") or {}
    out = []
    for g in groups(focus):
        key = _KEYCAP[g["g"] - 1] if g["g"] <= len(_KEYCAP) else f"{g['g']}."
        out.append(f"{key} *{g['ar'] if ar else g['en']}*")
        for n in g["items"]:
            it = by_n[n]
            use = (dec.get(str(n)) or {}).get("use") or it["proposed"]
            out.append(f"   • {it.get('repo_title') or it.get('repo')} · `{it.get('file')}` — "
                       f"{_USE_LABEL[use][1 if ar else 0]}")
        out.append("")
    return "\n".join(out).strip()


def parse_groups(text: str, focus: dict) -> dict:
    """«2 ما نلمسه، 3 نستعمل» on the grouped card → {item n: use} (a group
    number covers every item in it). PURE."""
    gs = groups(focus)
    got = parse(text, len(gs))
    out: dict = {}
    for gi, use in got.items():
        for n in gs[gi - 1]["items"]:
            out[n] = use
    return out


def accept_rest(focus: dict, *, user_id: str = "") -> list:
    """Every undecided key item takes Squad's recommendation (said plainly on
    the card; recorded explicit=False, default=True). PURE (mutates)."""
    dec = focus.setdefault("decisions", {})
    done = []
    for it in focus.get("items") or []:
        if str(it["n"]) not in dec:
            dec[str(it["n"])] = {"use": it["proposed"], "by": user_id, "explicit": False,
                                 "default": True}
            done.append(it["n"])
    return done


def left_line(left: list, lang: str) -> str:
    """Kept for callers; the grouped card already says what is open."""
    return ""


def decided(ini: dict) -> dict:
    """{items: [{file, repo, use}], unreviewed} for the plan checks. PURE."""
    cj = ini.get("charter_json") or {}
    f = ((cj.get("review") or {}).get("focus")) or {}
    dec = f.get("decisions") or {}
    items = [{"file": it["file"], "repo": it.get("repo_title") or it["repo"],
              "use": (dec.get(str(it["n"])) or {}).get("use") or ""}
             for it in f.get("items") or [] if str(it["n"]) in dec]
    return {"items": items, "unreviewed": cj.get("inventory_unreviewed") or None}


def unreviewed(ini: dict) -> Optional[dict]:
    return (ini.get("charter_json") or {}).get("inventory_unreviewed") or None


def unreviewed_line(uv: Optional[dict], lang: str) -> str:
    if not uv:
        return ""
    return _t(lang, f"⚠️ {uv.get('accepted')} inventory items were accepted in "
                    f"{uv.get('seconds')} s without a review — the plan treats them as "
                    "UNCONFIRMED; say which ones matter if any.",
              f"⚠️ {uv.get('accepted')} جزء من الجرد انقبلوا بـ{uv.get('seconds')} ثانية بدون "
              "مراجعة — الخطة بتعاملهم «غير مؤكدين»؛ قلّي إذا في شي منهم مهم.")


def prompt_block(ini: dict) -> str:
    d = decided(ini)
    parts = []
    if d["items"]:
        parts.append("OWNER'S DECISION PER KEY EXISTING ITEM (binding — REUSE = call / use it as "
                     "is, EXTEND = change it in place, AVOID = do not change or build on it):\n- "
                     + "\n- ".join(f"{x['repo']} · {x['file']}: {x['use'].upper()}"
                                   for x in d["items"]))
    if d["unreviewed"]:
        uv = d["unreviewed"]
        parts.append(f"UNREVIEWED INVENTORY: {uv.get('accepted')} items were accepted in "
                     f"{uv.get('seconds')} s without a real review — treat them as unconfirmed; "
                     "do not rely on them without an explicit check in the step.")
    return "\n\n".join(parts)


def plan_problems(plan: dict, focus: dict) -> list:
    """A plan step that changes an item the owner said to AVOID. PURE."""
    avoid = [x for x in (focus or {}).get("items") or [] if x.get("use") == "avoid"]
    if not avoid:
        return []
    errs = []
    for f in (plan or {}).get("features") or []:
        for m in f.get("milestones") or []:
            for sp in m.get("specs") or []:
                files = " ".join(str(x) for x in sp.get("files") or sp.get("file_scopes") or [])
                txt = f"{sp.get('brief') or ''} {files}"
                for x in avoid:
                    if x["file"] and x["file"] in txt:
                        errs.append(f"'{sp.get('title')}' changes {x['file']}, which the "
                                    "decision-maker said to AVOID in the inventory review")
                        break
    return errs


def speed(started_at: str, accepted: int, *, now: Optional[datetime] = None) -> Optional[dict]:
    """> BULK_ITEMS accepted < BULK_SECONDS after the review started → unreviewed. PURE."""
    if int(accepted or 0) <= BULK_ITEMS or not started_at:
        return None
    try:
        t0 = datetime.fromisoformat(str(started_at).replace("Z", "+00:00"))
    except ValueError:
        log.warning("inventory_focus_bad_started_at", raw=str(started_at)[:40])
        return None
    now = now or datetime.now(timezone.utc)
    secs = max(0, int((now - t0).total_seconds()))
    if secs >= BULK_SECONDS:
        return None
    return {"accepted": int(accepted), "seconds": secs, "at": now.isoformat()}


def finish_gate(review_state: Optional[dict], user_id: str = "") -> list:
    """corrections.finish (2026-10-31: never refuses): every focus item still
    without a decision takes Squad's recommendation. Returns the numbers
    defaulted now. PURE (mutates review_state)."""
    f = (review_state or {}).get("focus")
    if not f:
        return []
    return accept_rest(f, user_id=user_id)


def record(tenant_id: str, iid: str, focus: dict, user_id: str) -> Optional[int]:
    """The decisions as one ACTIVE decision_log row (audit + memory). Never raises."""
    try:
        from initiatives import store  # noqa: PLC0415
        dec = focus.get("decisions") or {}
        body = {"items": [{**it, "use": dec.get(str(it["n"]), {}).get("use"),
                           "default": bool(dec.get(str(it["n"]), {}).get("default"))}
                          for it in focus.get("items") or []]}
        n_def = sum(1 for x in body["items"] if x["default"])
        outcome = (f"Squad's recommendation accepted for {n_def} item(s)" if n_def
                   else "decided item by item")
        with store._db().get_cursor() as cur:
            return store.insert_decision(
                cur, tenant_id=tenant_id, initiative_id=iid, decision_type="inventory_focus",
                title=f"Inventory review: explicit decision on the {len(body['items'])} key items",
                body=body, source="review:focus", snapshot={"A": user_id}, status="active",
                decided_by=user_id, outcome=outcome)
    except Exception as e:
        log.warning("inventory_focus_record_failed", initiative_id=iid, error=str(e)[:200])
        return None
