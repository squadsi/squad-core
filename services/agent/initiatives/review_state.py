"""initiatives/review_state.py — the second discussion ("inventory review", R4.6). Pure.

After the inventory sweep the project sits in status inventory_review. Squad
walks the A through the report ONE topic at a time:

    summary  →  conflicts (one topic each)  →  dead items  →  uncertain items
             →  "please confirm" items (relevance 0.5–0.85, most doubtful first)

Each topic lists at most TOPIC_ITEMS numbered items. The owner answers in his
own words ("PayPal remove it", "2 is alive", "the two are old/new"); the reply
becomes a STRUCTURED correction:

    {"action": "exclude" | "include" | "health" | "resolve_conflict" | "note",
     "keys": [atlas keys], "health": working|dead|partial, "note": str,
     "conflict": {"key", "resolution": keep_all|primary, "primary_key"},
     "label": human-readable summary}

Mapping a reply = deterministic rules for explicit replies (numbers + a clear
verb) and Jev (decision type inventory_correction, a CHOICE over the
candidate corrections of the topic) for free text — see corrections.py. This
module only builds topics / candidates / the overlay of human decisions on a
report; nothing here touches the DB.

overlay(): the report as the owner corrected it — excluded items leave the
summary (kept in the appendix, flagged), confirmed items count even below the
threshold, the owner's alive/dead verdict replaces the computed health
(computed one kept as health_computed), decided conflicts move to
resolved_conflicts. Idempotent: it always starts from the raw values.
"""
from __future__ import annotations

import copy
import hashlib
import re
from typing import Iterable, Optional

from initiatives import inventory_report as rep

TOPIC_ITEMS = 8
MAX_ITEM_TOPICS = 5          # per section (dead / uncertain / band)
BAND_HIGH = 0.85
ACTIONS = ("exclude", "include", "health", "resolve_conflict", "note")
HEALTH_VALUES = ("working", "partial", "dead", "uncertain")

_W = r"(?:^|[\s,.;:!؟?()\-])"
NEXT_WORDS = {"next", "skip", "continue", "go on", "ok next", "التالي", "اللي بعده", "كمل",
              "كمّل", "تخطي", "تخطى", "بعدين", "التالية"}
DONE_WORDS = {"done", "finish", "finished", "end review", "خلصنا", "خلص", "انتهينا", "خلصت"}
STOP_WORDS = {"stop", "pause", "cancel", "exit", "quit", "وقف", "إلغاء", "الغاء", "بطّل", "بطل"}
YES_WORDS = {"yes", "y", "confirm", "confirmed", "correct", "right", "ok", "okay", "sure", "yep",
             "نعم", "اي", "إي", "ايه", "أيوه", "ايوه", "اكيد", "أكيد", "تمام", "صح", "مظبوط",
             "موافق", "أكد", "اكد", "ثبت", "ثبّت"}
NO_WORDS = {"no", "n", "nope", "wrong", "not right", "لا", "لأ", "غلط", "مش هيك", "مو هيك"}
BACK_WORDS = {"back", "previous", "رجوع", "ارجع", "السابق"}

_RX_EXCLUDE = re.compile(
    r"\b(remove|delete|exclude|drop|not\s+(?:a\s+)?(?:payment|payments|paying|part)|"
    r"isn'?t\s+(?:payment|payments|part)|unrelated|not\s+related|nothing\s+to\s+do|"
    r"doesn'?t\s+belong|out\s+of\s+scope)\b"
    r"|(شيل|شيلو|شيله|شيلها|احذف|احذفو|امسح|امسحو|مش\s*(?:تبع\s*)?(?:ال)?دفع|مو\s*(?:تبع\s*)?(?:ال)?دفع|"
    r"ما\s*(?:إ|ا)?لو\s*علاقة|مالو\s*علاقة|مالها\s*علاقة|ما\s*(?:إ|ا)?لها\s*علاقة|مش\s*تبع|برا\s*المشروع|برّا)",
    re.I)
_RX_DEAD = re.compile(
    r"\b(dead|unused|not\s+used|no\s+longer\s+used|old|legacy|deprecated|obsolete|abandoned)\b"
    r"|(ميت|ميّت|قديم|قديمة|مش\s*مستعمل|مو\s*مستعمل|مش\s*مستخدم|ما\s*حدا\s*بيستعمل|مهجور|ملغي)",
    re.I)
_RX_ALIVE = re.compile(
    r"\b(alive|in\s+use|used|working|live|active|current|new|newer|main|primary)\b"
    r"|(شغال|شغّال|شغالة|شغّالة|مستعمل|مستعملة|مستخدم|حي|جديد|الجديد|الأساسي|الاساسي|الرئيسي)",
    re.I)
_RX_INCLUDE = re.compile(
    r"\b(keep|correct|right|belongs|is\s+(?:a\s+)?payment|are\s+payments?|part\s+of)\b"
    r"|(خليه|خليها|خليهم|صح|تبع\s*(?:ال)?دفع|من\s*(?:ال)?دفع)", re.I)
_RX_ALL = re.compile(r"\b(all|every|both|everything)\b|(كلهم|كلها|الكل|الاثنين|التنين|الإثنين|كل\s*شي)",
                     re.I)
_RX_BOTH_USED = re.compile(
    r"\b(both|all)\b.*\b(used|needed|alive|working|different|separate|in\s+use)\b"
    r"|(الاثنين|التنين|كلهم|كلها).*(مستعمل|شغال|شغّال|مختلف|لازم|منفصل)", re.I)
_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")

PROVIDER_ALIASES = {
    "stripe": ("stripe", "سترايب", "ستريب"), "paypal": ("paypal", "pay pal", "باي بال", "بايبال"),
    "tamara": ("tamara", "تمارا"), "tabby": ("tabby", "تابي"), "paymob": ("paymob", "بايموب"),
    "tap": ("tap payments", "tap gateway", "gotap"), "paytabs": ("paytabs", "باي تابز"),
    "credimax": ("credimax", "كريدي ماكس", "كريديماكس"), "hyperpay": ("hyperpay", "هايبر باي"),
    "moyasar": ("moyasar", "ميسر"), "checkout_com": ("checkout.com",),
    "revenuecat": ("revenuecat", "revenucate"), "apple_pay": ("apple pay", "applepay", "ابل باي"),
    "google_pay": ("google pay", "googlepay"), "mada": ("mada", "مدى"),
    "myfatoorah": ("myfatoorah", "ماي فاتورة"),
}


def norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower().strip(".!؟?"))


def is_word(text: str, words: set) -> bool:
    return norm(text) in words


# ── keys ──────────────────────────────────────────────────────────────────

def conflict_key(c: dict) -> str:
    """Stable id of a conflict across reruns: rule + provider + repos (+ the
    version family). Places/lines may move; the question stays the same."""
    raw = "|".join([c.get("rule") or "", c.get("provider") or "",
                    ",".join(sorted(c.get("repos") or [])), c.get("family") or ""])
    return "cf_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _place_file(place: str) -> tuple[str, Optional[int]]:
    """'repo/path/file.cs:402 (Name)' → ('repo/path/file.cs', 402)."""
    s = re.sub(r"\s+\(.*\)\s*$", "", place or "").strip()
    m = re.match(r"^(.*?):(\d+)$", s)
    return (m.group(1), int(m.group(2))) if m else (s, None)


def conflict_item_keys(c: dict, items: Iterable[dict]) -> list[list[str]]:
    """For each place of a conflict: the atlas keys of the report items there
    (symbol item at that line first, else the file item)."""
    if c.get("place_keys"):
        return [list(k) for k in c["place_keys"]]
    by_file: dict = {}
    for it in items or []:
        by_file.setdefault(f"{it.get('repo')}/{it.get('file')}", []).append(it)
    out: list[list[str]] = []
    for pl in c.get("places") or []:
        f, line = _place_file(pl)
        its = by_file.get(f) or []
        sym = [i["key"] for i in its if i.get("level") == "symbol" and line and i.get("line") == line]
        files = [i["key"] for i in its if i.get("level") == "file"]
        out.append(sym or files[:1])
    return out


# ── overlay of human decisions ───────────────────────────────────────────

def _relevant(it: dict, thr: float) -> bool:
    if it.get("excluded"):
        return False
    if it.get("confirmed"):
        return True
    r = it.get("relevance")
    return r is not None and float(r) >= thr


def overlay(report: dict, links: Iterable[dict], resolutions: Optional[dict] = None) -> dict:
    """The report with the owner's corrections applied (see module doc).
    links = human-set initiative_code_links rows (atlas_key, status,
    health_override, note, decision_id); resolutions = {conflict_key: {...}}."""
    out = copy.deepcopy(report or {})
    resolutions = resolutions or {}
    by_key = {r.get("atlas_key"): r for r in links or [] if r.get("atlas_key")}
    thr = float((out.get("summary") or {}).get("threshold") or 0.5)
    counts = {"excluded": 0, "confirmed": 0, "health_overrides": 0, "notes": 0,
              "resolved_conflicts": 0}
    items = out.get("items") or []
    for it in items:
        if "health_computed" in it:                     # idempotent: restore raw
            it["health"] = it.pop("health_computed")
        for k in ("excluded", "confirmed", "human"):
            it.pop(k, None)
        h = by_key.get(it.get("key"))
        if not h:
            continue
        it["human"] = {k: h.get(k) for k in ("status", "health_override", "note", "decision_id")
                       if h.get(k) not in (None, "")}
        if h.get("status") == "rejected":
            it["excluded"] = True
            counts["excluded"] += 1
        elif h.get("status") == "confirmed":
            it["confirmed"] = True
            counts["confirmed"] += 1
        if h.get("health_override"):
            it["health_computed"] = it.get("health")
            it["health"] = h["health_override"]
            counts["health_overrides"] += 1
        if h.get("note"):
            counts["notes"] += 1
    all_conf = out.get("conflicts_all")
    if all_conf is None:
        all_conf = list(out.get("conflicts") or []) + list(out.get("resolved_conflicts") or [])
    open_c, done_c = [], []
    for c in all_conf:
        c = dict(c)
        c.setdefault("key", conflict_key(c))
        c.pop("resolved", None)
        res = resolutions.get(c["key"])
        if res:
            c["resolved"] = {k: res.get(k) for k in ("label", "decision_id", "resolution")}
            done_c.append(c)
        else:
            open_c.append(c)
    counts["resolved_conflicts"] = len(done_c)
    out["conflicts_all"] = all_conf
    out["conflicts"] = open_c
    out["resolved_conflicts"] = done_c
    view = []
    for it in items:
        if it.get("excluded"):
            continue
        if it.get("confirmed") and (it.get("relevance") is None or float(it["relevance"]) < thr):
            it = dict(it, relevance=thr)
        view.append(it)
    out["summary"] = rep.summarize(view, open_c, thr, out.get("repos") or [])
    out["review"] = counts
    return out


# ── topics ────────────────────────────────────────────────────────────────

def item_label(it: dict, technical: bool) -> str:
    app = it.get("repo_title") or it.get("repo_label") or it.get("repo") or ""
    if technical:
        loc = f"{it.get('repo')}/{it.get('file')}" + (f":{it['line']}" if it.get("line") else "")
        if it.get("level") == "symbol":
            loc += f" <{str(it.get('item_name') or '')[:80]}>"
        return loc
    base = (it.get("file") or "").rsplit("/", 1)[-1]
    if it.get("level") == "symbol":
        base = f"{str(it.get('item_name') or '')[:60]} ({base})"
    return f"{base} — {app}"


def _entry(n: int, it: dict) -> dict:
    return {"n": n, "key": it["key"], "level": it.get("level"), "repo": it.get("repo"),
            "repo_title": it.get("repo_title") or it.get("repo_label") or it.get("repo"),
            "file": it.get("file"), "line": it.get("line"), "item_name": it.get("item_name"),
            "providers": (it.get("providers") or [])[:4], "relevance": it.get("relevance"),
            "health": it.get("health"), "role": it.get("role")}


def _chunks(kind: str, items: list[dict], limit_topics: int) -> list[dict]:
    out = []
    for i in range(0, len(items), TOPIC_ITEMS):
        if len(out) >= limit_topics:
            break
        part = items[i:i + TOPIC_ITEMS]
        out.append({"kind": kind, "items": [_entry(n, it) for n, it in enumerate(part, 1)],
                    "part": len(out) + 1, "total_items": len(items)})
    return out


def build_topics(report: dict) -> list[dict]:
    """Topics for the walk from an OVERLAID report (human decisions applied):
    already-decided items/conflicts are not asked again."""
    thr = float((report.get("summary") or {}).get("threshold") or 0.5)
    items = [i for i in report.get("items") or [] if _relevant(i, thr) and i.get("key")]
    undecided = [i for i in items if not i.get("human")]
    topics: list[dict] = [{"kind": "summary"}]
    for c in report.get("conflicts") or []:
        keys = conflict_item_keys(c, report.get("items") or [])
        topics.append({"kind": "conflict", "ckey": c.get("key") or conflict_key(c),
                       "rule": c.get("rule"), "provider": c.get("provider") or "",
                       "repos": c.get("repos") or [], "family": c.get("family"),
                       "files": c.get("files"),
                       "places": [{"n": n, "place": pl, "keys": keys[n - 1] if n - 1 < len(keys)
                                   else []} for n, pl in enumerate(c.get("places") or [], 1)][:12]})

    def files_first(its):
        return sorted(its, key=lambda i: (i.get("level") != "file", i.get("repo") or "",
                                          i.get("file") or "", i.get("line") or 0))
    dead = files_first([i for i in undecided if i.get("health") == "dead"])
    unsure = files_first([i for i in undecided if i.get("health") == "uncertain"])
    seen = {i["key"] for i in dead + unsure}
    band = sorted([i for i in undecided if i["key"] not in seen and i.get("relevance") is not None
                   and thr <= float(i["relevance"]) < BAND_HIGH and i.get("level") == "file"],
                  key=lambda i: (float(i["relevance"]), i.get("repo") or "", i.get("file") or ""))
    topics += _chunks("dead", dead, MAX_ITEM_TOPICS)
    topics += _chunks("uncertain", unsure, MAX_ITEM_TOPICS)
    topics += _chunks("band", band, MAX_ITEM_TOPICS)
    return topics


def new_state(report: dict, *, lang: str, user_id: str) -> dict:
    from initiatives.kickoff_state import now_iso  # noqa: PLC0415
    topics = build_topics(report)
    return {"stage": "walk", "idx": 0, "topics": topics, "pending": [], "lang": lang,
            "user_id": user_id, "run_version": report.get("version"), "started_at": now_iso(),
            "turns": [], "jev": []}


def add_turn(state: dict, role: str, text: str) -> None:
    from initiatives.kickoff_state import now_iso  # noqa: PLC0415
    turns = state.setdefault("turns", [])
    turns.append({"role": role, "text": (text or "")[:1500], "at": now_iso()})
    del turns[:-40]


def _t(lang: str, en: str, ar: str) -> str:
    return ar if (lang or "en").startswith("ar") else en


def section_counts(topics: list[dict]) -> dict:
    out = {"conflict": 0, "dead": 0, "uncertain": 0, "band": 0}
    for t in topics:
        if t["kind"] == "conflict":
            out["conflict"] += 1
        elif t["kind"] in out and t.get("part") == 1:
            out[t["kind"]] = t.get("total_items") or len(t.get("items") or [])
    return out


def render_topic(state: dict, report: dict, *, technical: bool) -> str:
    """The message for the current topic (in the state's language)."""
    lang = state.get("lang") or "en"
    topics = state.get("topics") or []
    idx = int(state.get("idx") or 0)
    if idx >= len(topics):
        return _t(lang, "That's everything I wanted to check with you. Reply 'done' to close the "
                        "review (the confirmed list becomes the project's code), or tell me "
                        "anything else to correct.",
                  "هيك خلص كل شي بدي راجعه معك. ردّ «خلصنا» لتتسكّر المراجعة (القائمة المؤكدة "
                  "بتصير كود المشروع)، أو قلّي أي تصحيح تاني.")
    t = topics[idx]
    head = f"[{idx + 1}/{len(topics)}] "
    if t["kind"] == "focus":   # 2026-10-29: an explicit decision per key item (inventory_focus)
        from initiatives import inventory_focus  # noqa: PLC0415
        return head + inventory_focus.render(state.get("focus") or {}, lang, technical=technical,
                                             report=report)
    hint = _t(lang, "Reply in your own words, 'next' to skip, 'done' to finish.",
              "ردّ بكلامك، «التالي» للتخطي، «خلصنا» للإنهاء.")
    if t["kind"] == "summary":
        sc = section_counts(topics)
        body = rep.render_plain(report, lang, max_components=12)
        plan = _t(lang, f"I'll go through: {sc['conflict']} decision(s), {sc['dead']} part(s) that "
                        f"look unused, {sc['uncertain']} I'm unsure about, {sc['band']} I'd like "
                        "you to confirm. One at a time.",
                  f"رح يتراجع معك: {sc['conflict']} قرار، {sc['dead']} جزء شكله مش مستعمل، "
                  f"{sc['uncertain']} مش متأكد منهم، {sc['band']} بدي تأكيدك عليهم. واحد واحد.")
        return head + body + "\n\n" + plan + "\n" + _t(
            lang, "Anything wrong in this summary? Otherwise reply 'next'.",
            "في شي غلط بهالملخص؟ وإلا ردّ «التالي».")
    if t["kind"] == "conflict":
        en, ar = rep.RULE_TEXT.get(t.get("rule") or "", ("{apps}", "{apps}"))
        labels = {r.get("repo_name"): r.get("label") or r.get("repo_name")
                  for r in report.get("repos") or []}
        fmt = {"n": len(t.get("places") or []) if t.get("rule") == "multiple_webhook_receivers"
               else len(t.get("repos") or []),
               "p": rep.PROVIDER_NAMES.get(t.get("provider") or "", t.get("provider") or ""),
               "apps": ", ".join(labels.get(r, r) for r in t.get("repos") or []),
               "f": t.get("files") or 1}
        lines = [head + _t(lang, en, ar).format(**fmt)]
        if technical:
            for p in t.get("places") or []:
                lines.append(f"  {p['n']}. {p['place']}")
        lines.append(_t(lang, "e.g. 'both are used: one for funnels, one for SSO', '1 is old, 2 is "
                              "the current one', '2 isn't payments'. ",
                        "مثلاً «الاثنين مستعملين: واحد للفانلز وواحد للـSSO»، «1 قديم و2 هو الحالي»، "
                        "«2 مش تبع الدفع». ") + hint)
        return "\n".join(lines)
    intro = {
        "dead": (f"These look unused (no change in over a year and nothing in the code uses them) "
                 f"— part {t.get('part')}, {t.get('total_items')} in total. Is any still used?",
                 f"هدول شكلهم مش مستعملين (ما تغيّروا من أكتر من سنة وما في شي بالكود بيستعملهم) — "
                 f"جزء {t.get('part')}، المجموع {t.get('total_items')}. في شي منهم لسا مستعمل؟"),
        "uncertain": (f"I'm not sure whether these are still used — part {t.get('part')}, "
                      f"{t.get('total_items')} in total. Which are alive, which are old?",
                      f"مش متأكد إذا هدول لسا مستعملين — جزء {t.get('part')}، المجموع "
                      f"{t.get('total_items')}. مين شغّال ومين قديم؟"),
        "band": (f"I think these are part of {report.get('capability_label') or 'this project'}, "
                 f"but please confirm — part {t.get('part')}, {t.get('total_items')} in total. "
                 "Anything that doesn't belong?",
                 f"بعتقد هدول من {report.get('capability_label_ar') or report.get('capability_label') or 'المشروع'}"
                 f"، بس أكّدلي — جزء {t.get('part')}، المجموع {t.get('total_items')}. في شي مش منهم؟"),
    }[t["kind"]]
    by_key = {i.get("key"): i for i in report.get("items") or []}
    lines = [head + _t(lang, *intro)]
    for e in t.get("items") or []:
        it = by_key.get(e["key"]) or e
        extra = ""
        if technical and e.get("relevance") is not None:
            extra = f" (rel {float(e['relevance']):.2f})"
        lines.append(f"  {e['n']}. {item_label(it, technical)}{extra}")
    ex = {"dead": ("e.g. '3 is still used', 'all old', 'none of them'.",
                   "مثلاً «3 لسا مستعمل»، «كلهم قديمين»، «ولا واحد»."),
          "uncertain": ("e.g. '1 and 4 are alive, the rest old'.",
                        "مثلاً «1 و4 شغّالين، والباقي قديم»."),
          "band": ("e.g. '2 isn't payments', 'all correct'.", "مثلاً «2 مش تبع الدفع»، «كلهم صح».")}
    lines.append(_t(lang, *ex[t["kind"]]) + " " + hint)
    return "\n".join(lines)


# ── reply → corrections (deterministic part) ─────────────────────────────

def numbers_in(text: str, max_n: int) -> list[int]:
    s = (text or "").translate(_AR_DIGITS)
    out = []
    for m in re.finditer(r"(?<![\w.])#?(\d{1,2})(?![\w.])", s):
        n = int(m.group(1))
        if 1 <= n <= max_n and n not in out:
            out.append(n)
    return out


def providers_in(text: str) -> list[str]:
    low = (text or "").lower()
    return [p for p, al in PROVIDER_ALIASES.items() if any(a in low for a in al)]


def _verb(text: str) -> str:
    if _RX_EXCLUDE.search(text or ""):
        return "exclude"
    if _RX_DEAD.search(text or ""):
        return "dead"
    if _RX_ALIVE.search(text or ""):
        return "alive"
    if _RX_INCLUDE.search(text or ""):
        return "include"
    return ""


def make(action: str, keys: list[str], *, label_en: str, label_ar: str, health: str = "",
         note: str = "", conflict: Optional[dict] = None) -> dict:
    c = {"action": action, "keys": list(dict.fromkeys(k for k in keys if k)),
         "label_en": label_en[:300], "label_ar": label_ar[:300]}
    if health:
        c["health"] = health
    if note:
        c["note"] = note[:1000]
    if conflict:
        c["conflict"] = conflict
    return c


def _items_desc(entries: list[dict], technical: bool = False) -> str:
    names = [(e.get("item_name") if e.get("level") == "symbol" else
              (e.get("file") or "").rsplit("/", 1)[-1]) or "?" for e in entries[:4]]
    more = f" +{len(entries) - 4}" if len(entries) > 4 else ""
    return ", ".join(str(n)[:60] for n in names) + more


def item_correction(verb: str, entries: list[dict], note: str = "") -> Optional[dict]:
    keys = [e["key"] for e in entries]
    d = _items_desc(entries)
    if verb == "exclude":
        return make("exclude", keys, label_en=f"Not part of this project: {d}",
                    label_ar=f"مش من هالمشروع: {d}", note=note)
    if verb == "dead":
        return make("health", keys, health="dead", label_en=f"Old / no longer used: {d}",
                    label_ar=f"قديم / مش مستعمل: {d}", note=note)
    if verb == "alive":
        return make("health", keys, health="working", label_en=f"Still in use: {d}",
                    label_ar=f"لسا مستعمل: {d}", note=note)
    if verb == "include":
        return make("include", keys, label_en=f"Confirmed as part of this project: {d}",
                    label_ar=f"مؤكد إنه من المشروع: {d}", note=note)
    return None


def provider_correction(verb: str, provider: str, report_items: list[dict], thr: float,
                        note: str = "") -> Optional[dict]:
    # only items where this provider is the ONLY provider named: a shared
    # PaymentsService that also does Stripe/Tamara must not vanish with "PayPal"
    its = [i for i in report_items if (i.get("providers") or []) == [provider] and i.get("key")
           and not i.get("excluded") and (i.get("confirmed") or (i.get("relevance") or 0) >= thr)]
    if not its:
        return None
    name = rep.PROVIDER_NAMES.get(provider, provider)
    keys = [i["key"] for i in its]
    if verb in ("exclude", ""):
        return make("exclude", keys, label_en=f"{name} is not part of this project ({len(keys)} parts)",
                    label_ar=f"{name} مش من هالمشروع ({len(keys)} جزء)", note=note)
    if verb == "dead":
        return make("health", keys, health="dead", label_en=f"{name} is old / unused ({len(keys)} parts)",
                    label_ar=f"{name} قديم / مش مستعمل ({len(keys)} جزء)", note=note)
    if verb == "alive":
        return make("health", keys, health="working", label_en=f"{name} is in use ({len(keys)} parts)",
                    label_ar=f"{name} مستعمل ({len(keys)} جزء)", note=note)
    return make("include", keys, label_en=f"{name} belongs to this project ({len(keys)} parts)",
                label_ar=f"{name} من هالمشروع ({len(keys)} جزء)", note=note)


def conflict_correction(topic: dict, resolution: str, *, primary: int = 0, note: str = "") -> dict:
    places = topic.get("places") or []
    ck = {"key": topic["ckey"], "rule": topic.get("rule"), "resolution": resolution}
    keys = [k for p in places for k in p.get("keys") or []]
    if resolution == "primary" and 1 <= primary <= len(places):
        pk = places[primary - 1].get("keys") or []
        ck["primary_keys"] = pk
        ck["old_keys"] = [k for p in places if p["n"] != primary for k in p.get("keys") or []]
        pl = places[primary - 1]["place"]
        return make("resolve_conflict", keys, conflict=ck, note=note,
                    label_en=f"{pl} is the current one; the others are older",
                    label_ar=f"{pl} هو الحالي؛ الباقي أقدم")
    if resolution == "exclude" and 1 <= primary <= len(places):
        ck["excluded_keys"] = places[primary - 1].get("keys") or []
        pl = places[primary - 1]["place"]
        return make("resolve_conflict", ck["excluded_keys"], conflict=ck, note=note,
                    label_en=f"{pl} is not part of this project",
                    label_ar=f"{pl} مش من هالمشروع")
    return make("resolve_conflict", keys, conflict=ck, note=note,
                label_en="All of them are needed (different purposes) — keep as they are"
                + (f": {note[:160]}" if note else ""),
                label_ar="كلهم لازمين (أغراض مختلفة) — بيضلّوا متل ما هم"
                + (f": {note[:160]}" if note else ""))


def rules_parse(text: str, topic: dict, report_items: list[dict], thr: float) -> list[dict]:
    """Deterministic mapping for EXPLICIT replies (numbers / provider names /
    'all' + a clear verb). [] when the reply needs interpretation (Jev)."""
    if not topic or topic.get("kind") == "summary":
        provs = providers_in(text)
        verb = _verb(text)
        if provs and verb:
            return [c for c in (provider_correction(verb, p, report_items, thr, note=text)
                                for p in provs) if c]
        return []
    if topic["kind"] == "conflict":
        places = topic.get("places") or []
        nums = numbers_in(text, len(places))
        if _RX_BOTH_USED.search(text or "") and not nums:
            return [conflict_correction(topic, "keep_all", note=text)]
        if len(nums) == 1 and _verb(text) == "exclude":
            return [conflict_correction(topic, "exclude", primary=nums[0], note=text)]
        if len(nums) == 2 and _RX_DEAD.search(text or "") and _RX_ALIVE.search(text or ""):
            s = (text or "").translate(_AR_DIGITS)
            pos = {n: m.start(1) for m in re.finditer(r"(?<![\w.])#?(\d{1,2})(?![\w.])", s)
                   for n in [int(m.group(1))] if n in nums}
            alive = [m.start() for m in _RX_ALIVE.finditer(s)]
            dead = [m.start() for m in _RX_DEAD.finditer(s)]

            def lean(n: int) -> int:  # < 0: closer to a "new/current" word than to "old"
                return min(abs(pos[n] - a) for a in alive) - min(abs(pos[n] - d) for d in dead)
            primary = min(nums, key=lean)
            return [conflict_correction(topic, "primary", primary=primary, note=text)]
        return []
    entries = topic.get("items") or []
    m_rest = re.search(r"\b(the\s+)?(rest|others)\b|(الباقي|البقية|الباقيين)", text or "", re.I)
    head = (text or "")[:m_rest.start()] if m_rest else (text or "")
    nums = numbers_in(head, len(entries))
    verb = _verb(head) or _verb(text)
    if not verb:
        return []
    if nums:
        sel = [e for e in entries if e["n"] in nums]
        out = [item_correction(verb, sel, note=text)]
        rest = [e for e in entries if e["n"] not in nums]
        if m_rest and rest:
            v2 = _verb((text or "")[m_rest.start():])
            if v2 and v2 != verb:
                out.append(item_correction(v2, rest, note=text))
        return [c for c in out if c]
    if _RX_ALL.search(text or ""):
        c = item_correction(verb, entries, note=text)
        return [c] if c else []
    provs = providers_in(text)
    if provs:
        return [c for c in (provider_correction(verb, p, report_items, thr, note=text)
                            for p in provs) if c]
    return []


# ── Jev candidates (free-text replies) ───────────────────────────────────

def candidates(topic: dict, text: str, report_items: list[dict], thr: float) -> dict:
    """{label: (description, correction|None)} — the CHOICE Jev picks from."""
    out: dict = {}
    for p in providers_in(text):
        for verb, tag in (("exclude", "xp"), ("dead", "dp"), ("alive", "ap")):
            c = provider_correction(verb, p, report_items, thr, note=text)
            if c:
                out[f"{tag}_{p}"] = (c["label_en"], c)
    kind = (topic or {}).get("kind")
    if kind == "conflict":
        out["keep_all"] = ("All the places are needed / used for different purposes",
                           conflict_correction(topic, "keep_all", note=text))
        for p in topic.get("places") or []:
            out[f"p{p['n']}"] = (f"Place {p['n']} ({p['place'][:120]}) is the current/main one; "
                                 "the others are old",
                                 conflict_correction(topic, "primary", primary=p["n"], note=text))
            out[f"x{p['n']}"] = (f"Place {p['n']} ({p['place'][:120]}) is not part of this project",
                                 conflict_correction(topic, "exclude", primary=p["n"], note=text))
    elif kind in ("dead", "uncertain", "band"):
        entries = topic.get("items") or []
        for e in entries:
            d = _items_desc([e])
            out[f"x{e['n']}"] = (f"Item {e['n']} ({d}) is not part of this project",
                                 item_correction("exclude", [e], note=text))
            if kind != "band":
                out[f"a{e['n']}"] = (f"Item {e['n']} ({d}) is still used / alive",
                                     item_correction("alive", [e], note=text))
            out[f"d{e['n']}"] = (f"Item {e['n']} ({d}) is old / no longer used",
                                 item_correction("dead", [e], note=text))
        out["x_all"] = ("None of the listed items belong to this project",
                        item_correction("exclude", entries, note=text))
        if kind != "band":
            out["a_all"] = ("All the listed items are still used",
                            item_correction("alive", entries, note=text))
            out["d_all"] = ("All the listed items are old / unused",
                            item_correction("dead", entries, note=text))
        out["ok_all"] = ("All the listed items are correct as shown",
                         item_correction("include", entries, note=text))
    out["note"] = ("A general remark or explanation that changes nothing in the list",
                   make("note", [], label_en=f"Note: {text[:200]}", label_ar=f"ملاحظة: {text[:200]}",
                        note=text))
    out["unclear"] = ("The reply does not clearly say any of these", None)
    return out
