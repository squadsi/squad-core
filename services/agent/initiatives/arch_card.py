"""initiatives/arch_card.py — the architecture decision card's CONTENT (PURE).

Owner run 2026-10-26 23:2x (Acme Funnels): the integration card said
"Standalone module. Funnels Front calls FunnelsBack … FunnelsBack calls AI
Project" and listed "Your existing systems: V1, Main App, Python V2, AI
Project" — it OMITTED FunnelsBack and Funnels Front (almost nothing indexed),
although FunnelsBack is the NestJS/PostgreSQL skeleton that was the original
architecture mistake, and the owner's sheet says Backend V1 (C# / SQL Server).
It came in English to an Arabic owner with "Reply 'ok'". Now:

* every repo IN SCOPE is listed with its stack — "stack unknown, almost
  nothing indexed" when the code index can't tell (never silently dropped);
* the owner's own statements (project sheet constraints / decisions / goal /
  kickoff answers that name a technology or a repo) are quoted;
* a proposal (or a repo in scope) whose language / database contradicts them
  is flagged with ⚠️ and the RECOMMENDATION follows the owner's statement;
* a proposal that relies on a repo whose stack can't be seen gets ⚠️ too;
* the text is in the user's language; the card has buttons
  (✅ موافق = the recommendation stands · ✏️ غيّر · ❓ سؤال) — chat/cards 'arch'.

Everything here is PURE (unit-tested); initiatives/architecture.py reads the
facts and asks.
"""
from __future__ import annotations

import re
from typing import Iterable, Optional

# backend language families (a front-end framework is never a "language
# conflict": an Angular front + a C# API is normal)
LANG_FAMILIES = (
    ("C# .NET", re.compile(r"(c#|\.net\b|dotnet|asp\.net|csharp|سي شارب)", re.I)),
    ("Node.js / TypeScript", re.compile(r"\b(nest\.?js|node\.?js|express(\.js)?|nestjs)\b", re.I)),
    ("Python", re.compile(r"\b(python|django|fastapi|flask)\b", re.I)),
    ("Java", re.compile(r"\b(java|spring( boot)?)\b", re.I)),
    ("PHP", re.compile(r"\b(php|laravel)\b", re.I)),
    ("Ruby", re.compile(r"\b(ruby|rails)\b", re.I)),
    ("Go", re.compile(r"\bgolang\b", re.I)),
)
DB_FAMILIES = (
    ("SQL Server", re.compile(r"(mssql|ms ?sql|sql ?server|t-?sql)", re.I)),
    ("PostgreSQL", re.compile(r"(postgres(ql)?|npgsql|\bpg\b)", re.I)),
    ("MySQL", re.compile(r"\b(mysql|maria ?db)\b", re.I)),
    ("MongoDB", re.compile(r"\bmongo(db)?\b", re.I)),
    ("SQLite", re.compile(r"\bsqlite\b", re.I)),
)
FRONTEND = ("Angular", "React", "Next.js", "Vue")
THIN_FILES = 5     # a repo with fewer indexed files: "almost nothing indexed"
AXES = ("language", "database")
AXIS_CATS = {"language": "language_framework", "database": "database"}


def t(en: str, ar: str, lang: str) -> str:
    return ar if (lang or "en").startswith("ar") else en


def text_families(text: str) -> dict:
    """{'language': {...}, 'database': {...}} named in a text. PURE."""
    s = text or ""
    return {"language": {n for n, rx in LANG_FAMILIES if rx.search(s)},
            "database": {n for n, rx in DB_FAMILIES if rx.search(s)}}


def repo_families(stack: dict) -> dict:
    """The families of one repo's detected stack (stacks.summarize shape). A
    front-end-only repo has no backend language family. PURE."""
    if (stack or {}).get("sheet"):   # stack unknown in the code, stated in the sheet
        return text_families(stack["sheet"])
    lang = str((stack or {}).get("language") or "")
    fw = str((stack or {}).get("framework") or "")
    out = {"language": set(), "database": set()}
    if lang == "C# .NET":
        out["language"].add("C# .NET")
    elif lang == "Python":
        out["language"].add("Python")
    elif lang in ("TypeScript", "JavaScript"):
        fws = {f.strip() for f in fw.split(",") if f.strip()}
        if not fws or fws - set(FRONTEND):
            out["language"].add("Node.js / TypeScript")
    elif lang in ("Java", "Kotlin"):
        out["language"].add("Java")
    elif lang in ("PHP", "Ruby", "Go"):
        out["language"].add(lang)
    db = str((stack or {}).get("database") or "")
    for n, rx in DB_FAMILIES:
        if db and rx.search(db):
            out["database"].add(n)
    return out


def _squash(s: str) -> str:
    return re.sub(r"[^0-9a-z\u0600-\u06ff]", "", (s or "").lower())


def name_variants(name: str) -> list:
    """'Acme Backend V1' → ['acmebackendv1', 'backendv1']. PURE."""
    words = [w for w in re.split(r"\s+", (name or "").strip()) if w]
    out = [_squash(name)]
    if len(words) >= 3:
        out.append(_squash(" ".join(words[1:])))
    return [v for v in out if len(v) >= 5]


def mentioned(text: str, repos: Iterable[dict]) -> list:
    """The repos a text names (by name, or without the workspace prefix). PURE."""
    sq = _squash(text)
    return [r for r in repos or [] if any(v in sq for v in name_variants(r.get("name") or ""))]


# a line that only NAMES a repo ("Python V2 stays in scope for the reports")
# doesn't endorse its stack; one that says to use / follow it does
# (2026-10-27: "Python V2 in scope" turned PostgreSQL into "what you said")
_ENDORSE = re.compile(r"\b(use[sd]?|using|reuse|build (it )?(on|in)|based on|same as|like|extend|"
                      r"follow|on top of)\b|استعمل|استخدم|نفس|متل|مثل|زي", re.I)


# 2026-10-31 (Alex): a clause that says a repo stays as it is / is NOT used
# («لا تغيير في Python Backend V2», "V2 unchanged", "Funnels Back … deprecated")
# never adopts that repo's stack
_NEGATED = re.compile(
    r"\b(no changes?|unchanged|untouched|not (be )?(touched|changed|used|modified)|stays? as(-| )is|"
    r"deprecated|no longer|never|do(es)? not|don'?t|without (changing|touching))\b|"
    r"لا تغيير|بدون تغيير|دون تغيير|ما في تغيير|ما في أي تغيير|لا يتغير|لا تتغير|لا نغيّر|لا نغير|"
    r"كما هو|كما هي|زي ما هو|زي ما هي|متل ما هو|متوقف|متوقفان|مهمل|مش مستعمل|غير مستخدم|"
    r"لا يصل|لا تصل|لا نلمس|ما منلمس|لا يُضاف|لا يضاف|لا نضيف|لا ننشئ|لا نُنشئ", re.I)
_CLAUSE = re.compile(r"[.;؛،,\n]+|\s+·\s+|\s+(?:but|while|و?لكن|بينما)\s+")


def affirmative(text: str) -> str:
    """The text without its negated clauses ("…, no change to Python V2"). PURE."""
    parts = [p for p in _CLAUSE.split(text or "") if p and p.strip()]
    return " · ".join(p.strip() for p in parts if not _NEGATED.search(p))


def owner_families(owner_lines: list, repos: list, endorsed: Iterable[str] = ()) -> dict:
    fam = {"language": set(), "database": set()}
    # what the owner ACCEPTED (an answered proposal): the repos it relies on are his
    for ln in endorsed or []:
        ln = affirmative(ln)
        tf = text_families(ln)
        for ax in AXES:
            fam[ax] |= tf[ax]
        for r in mentioned(ln, repos):
            rf = repo_families(r)
            for ax in AXES:
                if not tf[ax]:
                    fam[ax] |= rf[ax]
    for ln in owner_lines or []:
        tf = text_families(ln)
        for ax in AXES:
            fam[ax] |= tf[ax]
        if not _ENDORSE.search(ln or ""):
            continue
        for r in mentioned(ln, repos):
            rf = repo_families(r)
            for ax in AXES:
                if not tf[ax]:      # the line's own words win over the repo's stack
                    fam[ax] |= rf[ax]
    return fam


def conflicts(proposal_texts: list, owner_lines: list, repos: list,
              endorsed: Iterable[str] = ()) -> list:
    """Where a proposal contradicts what the owner stated. [{axis, proposal:
    [...], owner: [...], via: [repo names the proposal relies on]}].
    endorsed = proposals the owner already accepted (their repos count as his).
    PURE."""
    own = owner_families(owner_lines, repos)
    if endorsed:    # only ever WIDENS what the owner stated (never creates a conflict)
        wide = owner_families(owner_lines, repos, endorsed)
        own = {ax: (wide[ax] if own[ax] else set()) for ax in AXES}
    out = []
    joined = " / ".join(proposal_texts or [])
    tf = text_families(joined)
    relied = mentioned(joined, repos)
    for ax in AXES:
        prop = set(tf[ax])
        via = []
        for r in relied:
            rf = repo_families(r)[ax]
            prop |= rf
            if rf and own[ax] and rf - own[ax]:
                via.append(r.get("name") or "")
        extra = prop - own[ax] if own[ax] else set()
        if extra:
            out.append({"axis": ax, "proposal": sorted(extra), "owner": sorted(own[ax]),
                        "via": via})
    return out


def scope_conflicts(owner_lines: list, repos: list) -> list:
    """Repos IN SCOPE whose stack contradicts what the owner stated (e.g. a
    NestJS / PostgreSQL skeleton in a project the owner wants on C# / SQL
    Server). [{repo, axis, has: [...], owner: [...]}]. PURE."""
    own = owner_families(owner_lines, repos)
    out = []
    for r in repos or []:
        if r.get("role") not in (None, "", "target"):
            continue
        rf = repo_families(r)
        for ax in AXES:
            if own[ax] and rf[ax] and rf[ax] - own[ax]:
                out.append({"repo": r.get("name") or "", "axis": ax,
                            "has": sorted(rf[ax]), "owner": sorted(own[ax])})
    return out


def unknown_relied(proposal_texts: list, repos: list) -> list:
    """Repos a proposal relies on whose stack the code index can't show. PURE."""
    return [r.get("name") or "" for r in mentioned(" / ".join(proposal_texts or []), repos)
            if not r.get("known", bool(r.get("language"))) and not r.get("sheet")]


def repo_line(r: dict, lang: str) -> str:
    """'• FunnelsBack: Node.js … — almost nothing indexed (1 file)'. PURE."""
    name = r.get("name") or "?"
    if r.get("known", bool(r.get("language"))):
        body = str(r.get("label") or name)
        if not body.startswith(name):
            body = f"{name}: {body}"
    else:
        body = t(f"{name}: stack unknown", f"{name}: التقنيات مش معروفة", lang)
        hint = str(r.get("framework") or "")
        if hint:
            body += f" ({hint})"
    n = r.get("files")
    if n is not None and int(n or 0) < THIN_FILES:
        body += t(f" — ⚠️ almost nothing indexed ({int(n or 0)} file{'s' if n != 1 else ''})",
                  f" — ⚠️ تقريباً ما في كود مفهرس ({int(n or 0)} ملف)", lang)
    if r.get("role") == "context":
        body += t(" (read-only context)", " (للقراءة بس)", lang)
    return "• " + body


def _axis(ax: str, lang: str) -> str:
    return {"language": t("language", "اللغة", lang),
            "database": t("database", "قاعدة البيانات", lang)}[ax]


def conflict_lines(cf: list, scope: list, unknown: list, lang: str) -> list:
    out = []
    for c in cf:
        via = ", ".join(v for v in c.get("via") or [] if v)
        out.append(t(
            f"⚠️ Conflict ({_axis(c['axis'], 'en')}): the proposal uses "
            f"{' / '.join(c['proposal'])}" + (f" via {via}" if via else "")
            + f" — but you said {' / '.join(c['owner'])}.",
            f"⚠️ تعارض ({_axis(c['axis'], 'ar')}): الاقتراح بيستعمل {' / '.join(c['proposal'])}"
            + (f" عن طريق {via}" if via else "") + f" — بس انت قلت {' / '.join(c['owner'])}.",
            lang))
    seen = {(v, c["axis"]) for c in cf for v in c.get("via") or []}
    for s in scope:
        if (s["repo"], s["axis"]) in seen:
            continue
        out.append(t(
            f"⚠️ {s['repo']} is in this project and uses {' / '.join(s['has'])} "
            f"({_axis(s['axis'], 'en')}) — you said {' / '.join(s['owner'])}.",
            f"⚠️ {s['repo']} ضمن المشروع وبيستعمل {' / '.join(s['has'])} "
            f"({_axis(s['axis'], 'ar')}) — وانت قلت {' / '.join(s['owner'])}.", lang))
    for u in unknown:
        out.append(t(f"⚠️ The proposal relies on {u}, whose stack I can't see in the code — "
                     "don't approve it blindly.",
                     f"⚠️ الاقتراح بيعتمد على {u} وما بقدر شوف تقنياته بالكود — لا توافق عليه "
                     "عالعمياني.", lang))
    return out


def recommend(item: dict, *, cf: list, scope: list, owner_lines: list, repos: list,
              lang: str) -> str:
    """Squad's recommendation for one card ('' = none — Squad won't guess). PURE.

    A conflict with what the owner said → follow the owner. Else the
    proposal. Else (nothing proposed) the owner's statement for this topic,
    else — for language / database — the stack of the biggest known backend
    repo in scope."""
    cat = item.get("cat") or ""
    axis_cf = [c for c in cf if AXIS_CATS.get(c["axis"]) == cat or cat == "integration"]
    axis_scope = [s for s in scope if AXIS_CATS.get(s["axis"]) == cat or cat == "integration"]
    own = [ln for ln in owner_lines or [] if ln]
    if (axis_cf or axis_scope) and own:
        bad = sorted({v for c in axis_cf for v in c.get("via") or [] if v}
                     | {s["repo"] for s in axis_scope})
        said = " · ".join(x[:200] for x in own[:2])
        return t(f"follow what you said — «{said}»" + (f" (not {', '.join(bad)})" if bad else ""),
                 f"نمشي حسب كلامك — «{said}»" + (f" (مش {'، '.join(bad)})" if bad else ""), lang)
    texts = [x for x in item.get("texts") or [] if x]
    if texts:
        return " / ".join(x[:300] for x in texts[:3])
    if own and cat in ("language_framework", "database", "integration"):
        rel = [ln for ln in own if text_families(ln)["language" if cat != "database"
                                                    else "database"] or mentioned(ln, repos)]
        if rel:
            return " · ".join(x[:200] for x in rel[:2])
    if cat in ("language_framework", "database"):
        known = [r for r in repos or [] if r.get("known", bool(r.get("language")))
                 and r.get("role") in (None, "", "target")
                 and repo_families(r)["language"]]
        if known:
            best = max(known, key=lambda r: int(r.get("files") or 0))
            return t(f"the same as {best.get('name')}: {best.get('label') or ''}".rstrip(": "),
                     f"نفس {best.get('name')}: {best.get('label') or ''}".rstrip(": "), lang)
    return ""


def owner_relevant(owner_lines: list, cat: str, repos: list) -> list:
    """The owner's lines worth quoting on a card of this topic. PURE."""
    from initiatives.architecture import classify  # noqa: PLC0415
    out = []
    for ln in owner_lines or []:
        cats = classify(ln)
        if cat in cats or text_families(ln)["language"] or text_families(ln)["database"] \
                or (cat == "integration" and mentioned(ln, repos)):
            out.append(ln)
    return out[:3]


# ── 2026-10-27 owner: a SHORT, scannable card ────────────────────────────
#
# Alex (Slack, 06:38 UTC): the card was "overlapping, unreadable, unordered" —
# tracker, apology, counter, title, a 6-repo list, raw English quotes from the
# sheet, REASONING.md § paths, an English "Why" with [vibe: …] markers, the
# English proposal, two ⚠️ lines (one irrelevant), the recommendation again in
# English and a legend explaining the buttons. Now the main card is at most
# ~8 lines, ONE language (tech / repo names stay as they are):
#
#   🏗️ سؤال 3 من 6 · قاعدة البيانات          (header — approvals.send_question)
#   ⚠️ جوابك السابق ما وصل، جاوب مرة تانية     (only when relevant)
#   شو لازم نقرر: <one plain sentence>
#   💡 توصيتي: <ONE short sentence — a summary, never the pasted proposal>
#   ليش: <one sentence that points at what the owner said>
#   ⚠️ <at most ONE real conflict about THIS decision>
#   [✅ موافق] [✏️ غيّر] [❓ سؤال] [🔎 التفاصيل]
#
# Everything else (every repo + stack, the sheet quotes, workspace guidance,
# the plan's original text, its evidence, every conflict) lives behind
# 🔎 التفاصيل (details_text, paginated by chat/guide_cards.page_card).

# (canonical name, pattern, kind) — names shown on cards as they are
TECH = (
    ("ASP.NET Core", r"asp\.?net(\s*core)?", "language"),
    ("C#", r"c#|csharp|سي شارب", "language"),
    (".NET", r"(?<![\w.])\.net\b|\bdotnet\b", "language"),
    ("NestJS", r"\bnest\.?js\b", "language"),
    ("Node.js", r"\bnode(\.?js)?\b", "language"),
    ("Express", r"\bexpress\.?js\b", "language"),
    ("TypeScript", r"\btypescript\b", "language"),
    ("Python", r"\bpython\b", "language"),
    ("Django", r"\bdjango\b", "language"),
    ("FastAPI", r"\bfastapi\b", "language"),
    ("Flask", r"\bflask\b", "language"),
    ("Java", r"\bjava\b(?!script)", "language"),
    ("Spring Boot", r"\bspring( boot)?\b", "language"),
    ("PHP", r"\bphp\b", "language"),
    ("Laravel", r"\blaravel\b", "language"),
    ("Ruby on Rails", r"\brails\b", "language"),
    ("Go", r"\bgolang\b", "language"),
    ("SQL Server", r"mssql|ms ?sql\b|sql ?server|t-?sql", "database"),
    ("PostgreSQL", r"postgres(ql)?|npgsql", "database"),
    ("MySQL", r"\bmysql\b|\bmaria ?db\b", "database"),
    ("MongoDB", r"\bmongo(db)?\b", "database"),
    ("SQLite", r"\bsqlite\b", "database"),
    ("Redis", r"\bredis\b", "database"),
    ("Entity Framework", r"entity framework|\bef core\b", "database"),
    ("Angular", r"\bangular\b", "frontend"),
    ("React", r"\breact\b", "frontend"),
    ("Next.js", r"\bnext\.js\b", "frontend"),
    ("Vue", r"\bvue(\.js)?\b", "frontend"),
    ("AWS", r"\baws\b", "hosting"),
    ("Azure", r"\bazure\b", "hosting"),
    ("Google Cloud", r"\bgcp\b|google cloud", "hosting"),
    ("Docker", r"\bdocker\b", "hosting"),
    ("Kubernetes", r"\bkubernetes\b|\bk8s\b", "hosting"),
    ("Elastic Beanstalk", r"elastic ?beanstalk", "hosting"),
    ("Vercel", r"\bvercel\b", "hosting"),
    ("JWT", r"\bjwt\b", "auth"),
    ("OAuth", r"\boauth2?\b", "auth"),
    ("SSO", r"\bsso\b", "auth"),
    ("REST API", r"\brest(ful)?\b", "integration"),
    ("GraphQL", r"\bgraphql\b", "integration"),
    ("webhooks", r"\bwebhooks?\b", "integration"),
)
_TECH_RX = tuple((n, re.compile(p, re.I), k) for n, p, k in TECH)
_ALL_KINDS = {"language", "database", "frontend", "hosting", "auth", "integration"}
CAT_KINDS = {"database": {"database"}, "language_framework": {"language", "frontend"},
             "hosting": {"hosting"}, "auth": {"auth"}, "data_access": _ALL_KINDS,
             "integration": _ALL_KINDS}
CAT_AXES = {"database": ("database",), "language_framework": ("language",)}
MAX_LINES = 8

DECIDE = {
    "language_framework": ("Which language and framework the new code is written in.",
                           "بأي لغة برمجة منكتب الكود الجديد؟"),
    "database": ("Which database stores the project's data.",
                 "أي قاعدة بيانات منستعمل لبيانات المشروع؟"),
    "hosting": ("Where the project runs and how it is deployed.",
                "وين بيشتغل المشروع وكيف منّزله؟"),
    "auth": ("How users log in and what they may access.",
             "كيف المستخدمين بيسجّلوا دخول وشو صلاحياتهم؟"),
    "data_access": ("How the project reaches your existing systems and data.",
                    "كيف المشروع بيوصل للأنظمة والبيانات الموجودة؟"),
    "integration": ("How the project plugs into your existing product.",
                    "كيف بينربط المشروع مع المنتج الموجود؟"),
}


def tech_names(text: str, kinds: Optional[set] = None) -> list:
    """Canonical technology names a text mentions, in order of appearance
    ('ASP.NET Core' hides '.NET'). PURE."""
    hits = []
    for n, rx, k in _TECH_RX:
        if kinds is not None and k not in kinds:
            continue
        m = rx.search(text or "")
        if m:
            hits.append((m.start(), n))
    names = [n for _, n in sorted(hits)]
    if "ASP.NET Core" in names and ".NET" in names:
        names.remove(".NET")
    if "NestJS" in names and "Node.js" in names:
        names.remove("Node.js")
    if "ASP.NET Core" in names and "C#" in names:
        names.remove("ASP.NET Core")
        names[names.index("C#")] = "C# (ASP.NET Core)"
    return names


def _join(names: Iterable[str], lang: str) -> str:
    names = [n for n in names if n]
    ar = (lang or "en").startswith("ar")
    return (" و" if ar else " and ").join(
        [("، " if ar else ", ").join(names[:-1]), names[-1]]) if len(names) > 1 \
        else (names[0] if names else "")


def _name_rx(variant: str) -> Optional[re.Pattern]:
    words = [re.escape(w) for w in re.split(r"\s+", (variant or "").strip()) if w]
    return re.compile(r"[\s_-]*".join(words), re.I) if words else None


def sheet_stack(line: str, repo_name: str) -> str:
    """What the owner's line says ONE repo is built with ('FunnelsBack:
    ASP.NET Core C#' → 'ASP.NET Core C#'); '' when it doesn't say. PURE."""
    words = [w for w in (repo_name or "").split() if w]
    tries = [repo_name] + ([" ".join(words[1:])] if len(words) >= 3 else [])
    for v in tries:
        rx = _name_rx(v)
        m = rx.search(line or "") if rx else None
        if not m:
            continue
        tail = (line or "")[m.end():].lstrip(" :：-—–=(\t")
        phrase = re.split(r"[,;\n·)\]]|\.\s|\.$|\s[-—–]\s|\s(?:for|with|and|لـ|عشان)\s",
                          tail)[0].strip()[:60]
        if phrase and tech_names(phrase):
            return phrase
    return ""


def with_sheet(repos: list, owner_lines: list) -> list:
    """Repos whose stack the code index can't show but the owner's sheet
    states get it from the sheet (r['sheet']) — 'حسب ورقة المشروع' instead
    of ⚠️ unknown. PURE (copies)."""
    out = []
    for r in repos or []:
        r = dict(r)
        if not r.get("known", bool(r.get("language"))):
            for ln in owner_lines or []:
                s = sheet_stack(ln, r.get("name") or "")
                if s:
                    r["sheet"] = s
                    break
        out.append(r)
    return out


def _repo_tech(r: dict, kinds: set) -> list:
    if r.get("sheet"):
        return tech_names(r["sheet"], kinds)
    src = " ".join(str(r.get(k) or "") for k in ("language", "framework", "database"))
    return tech_names(src, kinds) or [x for x in (str(r.get("language") or ""),) if x
                                      and "language" in kinds]


def strip_markers(s: str) -> str:
    """'[vibe: REASONING.md § 3]' → '(📎 REASONING.md § 3)' (details only). PURE."""
    return re.sub(r"\[\s*vibe\s*:\s*([^\]]*)\]", r"(📎 \1)", s or "").strip()


def _clip(s: str, n: int) -> str:
    s = " ".join((s or "").split())
    return s if len(s) <= n else s[: n - 1].rstrip(" ,;:") + "…"


def _first_sentence(s: str, n: int = 110) -> str:
    s = re.sub(r"\[[^\]]*\]", "", " ".join((s or "").split()))
    m = re.search(r"(?<!\.\w)[.!?](\s|$)", s)
    return _clip(s[: m.start() + 1] if m else s, n)


def recommend_info(item: dict, *, cf: list, scope: list, owner_lines: list, repos: list,
                   lang: str) -> dict:
    """recommend() + HOW it was reached: {text, how: owner_conflict | proposal |
    owner | repo | '', basis: [owner lines] | repo dict}. PURE."""
    cat = item.get("cat") or ""
    axis_cf = [c for c in cf if AXIS_CATS.get(c["axis"]) == cat or cat == "integration"]
    axis_scope = [s for s in scope if AXIS_CATS.get(s["axis"]) == cat or cat == "integration"]
    own = [ln for ln in owner_lines or [] if ln]
    text = recommend(item, cf=cf, scope=scope, owner_lines=owner_lines, repos=repos, lang=lang)
    if not text:
        return {"text": "", "how": "", "basis": None}
    if (axis_cf or axis_scope) and own:
        return {"text": text, "how": "owner_conflict", "basis": own[:2],
                "axis_cf": axis_cf, "axis_scope": axis_scope}
    if [x for x in item.get("texts") or [] if x]:
        return {"text": text, "how": "proposal", "basis": None}
    if own and cat in ("language_framework", "database", "integration"):
        rel = [ln for ln in own if text_families(ln)["language" if cat != "database"
                                                    else "database"] or mentioned(ln, repos)]
        if rel:
            return {"text": text, "how": "owner", "basis": rel[:2]}
    known = [r for r in repos or [] if r.get("known", bool(r.get("language")))
             and r.get("role") in (None, "", "target") and repo_families(r)["language"]]
    best = max(known, key=lambda r: int(r.get("files") or 0)) if known else None
    return {"text": text, "how": "repo", "basis": best}


def _owner_phrase(lines: list, repos: list, kinds: set) -> tuple:
    """(repo name, tech) from the owner's sheet lines: ('FunnelsBack', 'C#'),
    ('', 'SQL Server'); ('', '') = nothing to point at. PURE."""
    for ln in lines or []:
        names = tech_names(ln, kinds) or tech_names(ln)
        if not names:
            continue
        rs = mentioned(ln, repos)
        return (rs[0].get("name") or "" if rs else ""), " / ".join(names[:3])
    return "", ""


def _phrase(p: tuple, lang: str) -> str:
    repo, tech = p
    if repo and tech:
        return t(f"{repo} on {tech}", f"{repo} بـ {tech}", lang)
    return tech


def main_parts(item: dict, *, repos: list, owner_lines: list, lang: str,
               stage: str = "plan", cf: Optional[list] = None, scope: Optional[list] = None,
               unknown: Optional[list] = None) -> dict:
    """The main card's sentences in ONE language: {decide, rec, why, warn,
    rec_generic, why_generic}. Never a pasted proposal, never [vibe …] /
    § paths, never English sentences in an Arabic card (tech / repo names
    stay). PURE."""
    cf, scope, unknown = cf or [], scope or [], unknown or []
    cat = item.get("cat") or ""
    kinds = CAT_KINDS.get(cat, _ALL_KINDS)
    ar = (lang or "en").startswith("ar")
    en_ar = DECIDE.get(cat) or ("What to decide for this part of the architecture.",
                                "شو منختار لهالجزء من المعمارية؟")
    out = {"decide": en_ar[1] if ar else en_ar[0], "rec": "", "why": "", "warn": "",
           "rec_generic": False, "why_generic": False}
    texts = [x for x in item.get("texts") or [] if x] if stage != "kickoff" else []
    info = recommend_info({**item, "texts": texts}, cf=cf, scope=scope,
                          owner_lines=owner_lines, repos=repos, lang=lang)
    how = info["how"]
    if not how:
        out["rec"] = t("I won't guess — press ✏️ Answer and tell me what it should be.",
                       "ما رح خمّن — اكبس ✏️ جاوب وقلّي شو لازم يكون.", lang)
        return out
    joined = " / ".join(texts)
    relied = mentioned(joined, repos)
    # ── what is recommended: names, not sentences
    names: list = []
    if how in ("owner_conflict", "owner"):
        for ln in info["basis"] or []:
            names += [n for n in tech_names(ln, kinds) if n not in names]
        if not names:
            fam = owner_families(info["basis"], repos)
            for ax in CAT_AXES.get(cat, AXES):
                names += sorted(fam[ax])
    elif how == "proposal":
        names = tech_names(joined, kinds)
        if not names and cat in CAT_AXES:
            for r in relied:
                names += [n for n in _repo_tech(r, kinds) if n not in names]
    elif how == "repo" and info["basis"]:
        names = _repo_tech(info["basis"], kinds)
    names = names[:3]
    nm = _join(names, lang)
    if nm and cat == "database":
        out["rec"] = t(f"Use {nm}.", f"نستعمل {nm}.", lang)
    elif nm and cat == "language_framework":
        out["rec"] = t(f"Write the new code in {nm}.", f"نكتب الكود الجديد بـ {nm}.", lang)
    elif nm and cat == "hosting":
        out["rec"] = t(f"Run it on {nm}.", f"نشغّله على {nm}.", lang)
    elif nm and cat == "auth":
        out["rec"] = t(f"Log in with {nm}.", f"تسجيل الدخول بـ {nm}.", lang)
    elif how in ("owner_conflict", "owner"):
        tag = f" ({nm})" if nm else ""
        out["rec"] = t(f"Follow your project sheet{tag}"
                       + (", not the plan's proposal." if how == "owner_conflict" else "."),
                       f"نمشي حسب ورقة المشروع{tag}"
                       + (" مش حسب اقتراح الخطة." if how == "owner_conflict" else "."), lang)
        out["rec_generic"] = not nm
    else:
        out["rec_generic"] = True
        refs = [r.get("name") or "" for r in relied][:3]
        if ar:
            tag = "، ".join([x for x in names + refs if x][:4])
            out["rec"] = "نمشي باقتراح الخطة" + (f" ({tag})" if tag else "") + "."
        else:
            out["rec"] = _first_sentence(joined) or "Go with the plan's proposal."
    # ── why: what the owner said (or the code), one sentence
    sheet_relied = [r for r in relied if r.get("sheet") and tech_names(r["sheet"], kinds)]
    if how in ("owner_conflict", "owner"):
        p = _owner_phrase(info["basis"], repos, kinds)
        out["why"] = t(f"As you wrote in the project sheet: {_phrase(p, 'en')}." if p[1] else
                       "As you wrote in the project sheet.",
                       f"متل ما كتبت بورقة المشروع: {_phrase(p, 'ar')}." if p[1] else
                       "متل ما كتبت بورقة المشروع.", lang)
    elif how == "repo" and info["basis"]:
        r = info["basis"]
        x = _join(_repo_tech(r, kinds), lang) or (r.get("language") or "")
        out["why"] = t(f"{r.get('name')} already uses {x} — no new technology.",
                       f"{r.get('name')} أصلاً بيستعمل {x}، فما منزيد تقنية جديدة.", lang)
    elif sheet_relied:
        r = sheet_relied[0]
        out["why"] = t(f"Per your project sheet: {r.get('name')} is {r['sheet']}.",
                       f"حسب ورقة المشروع: {r.get('name')} بـ {r['sheet']}.", lang)
    else:
        same = [r for r in relied if r.get("known", bool(r.get("language")))
                and set(_repo_tech(r, kinds)) & set(names)]
        own_p = _owner_phrase([ln for ln in owner_lines or []
                               if set(tech_names(ln, kinds)) & set(names)], repos, kinds)
        if own_p[1]:
            out["why"] = t(f"As you wrote in the project sheet: {_phrase(own_p, 'en')}.",
                           f"متل ما كتبت بورقة المشروع: {_phrase(own_p, 'ar')}.", lang)
        elif same:
            r = same[0]
            x = _join(sorted(set(_repo_tech(r, kinds)) & set(names)), lang)
            out["why"] = t(f"{r.get('name')} already uses {x}.",
                           f"{r.get('name')} أصلاً بيستعمل {x}.", lang)
        else:
            out["why_generic"] = True
            out["why"] = t("That's what the plan proposes from your existing code — details "
                           "under 🔎.", "هيك اقترحت الخطة بناءً على الكود الموجود — التفاصيل "
                           "بـ 🔎.", lang)
    # ── at most ONE ⚠️, only a real conflict about THIS decision
    axis_cf = [c for c in cf if AXIS_CATS.get(c["axis"]) == cat or cat == "integration"]
    rel_names = {r.get("name") for r in relied}
    # a repo in scope with another stack matters only when THIS proposal relies on
    # it (owner: "Python V2 in scope is not relevant to a DB decision unless proposed")
    axis_scope = [s for s in scope if s["repo"] in rel_names
                  and (AXIS_CATS.get(s["axis"]) == cat or cat == "integration")]
    unk = [u for u in unknown if u and not any(r.get("name") == u and r.get("sheet")
                                               for r in repos or [])]
    if axis_cf:
        c = axis_cf[0]
        p, o = " / ".join(c["proposal"]), " / ".join(c["owner"])
        out["warn"] = t(f"⚠️ The plan proposed {p}, but you wrote {o} — I went with yours.",
                        f"⚠️ الخطة اقترحت {p} بس انت كتبت {o} — مشيت حسب كلامك.", lang)
    elif axis_scope:
        s = axis_scope[0]
        h, o = " / ".join(s["has"]), " / ".join(s["owner"])
        out["warn"] = t(f"⚠️ {s['repo']} is in this project and uses {h} — not what you "
                        f"wrote ({o}).",
                        f"⚠️ {s['repo']} ضمن المشروع وبيستعمل {h} — غير اللي كتبته ({o}).", lang)
    elif unk:
        out["warn"] = t(f"⚠️ I can't see {unk[0]}'s stack in the code — check before you "
                        "approve.",
                        f"⚠️ ما بقدر شوف تقنيات {unk[0]} بالكود — تأكد قبل ما توافق.", lang)
    return out


def bidi(text: str, lang: str) -> str:
    """Arabic (RTL) text: a left-to-right mark after 'C#' / 'C++' so the '#'
    stays with its name ('C#.' rendered as '#C' otherwise). PURE."""
    if not (lang or "en").startswith("ar"):
        return text
    from chat import links  # noqa: PLC0415 — never an LRM inside a URL ('…/repo#readme')

    def mark(s: str) -> str:
        return re.sub(r"(?<=[A-Za-z])([#+]+)(?!\u200e)", "\\1\u200e", s)
    return links.map_text(text or "", mark) if links.enabled() else mark(text or "")


def render_body(parts: dict, lang: str) -> str:
    """Lines 3-6 of the card (the header + notice come from send_question). PURE."""
    lines = [t("*What to decide:* ", "*شو لازم نقرر:* ", lang) + parts["decide"],
             t("💡 *My recommendation:* ", "💡 *توصيتي:* ", lang) + parts["rec"]]
    if parts.get("why"):
        lines.append(t("*Why:* ", "*ليش:* ", lang) + parts["why"])
    if parts.get("warn"):
        lines.append(parts["warn"])
    return bidi("\n".join(lines), lang)


def header(label: str, n: int, total: int, lang: str) -> str:
    """'🏗️ سؤال 3 من 6 · قاعدة البيانات' (one question: '🏗️ قرار معماري · …'). PURE."""
    if total and total > 1:
        head = t(f"Question {n} of {total}", f"سؤال {n} من {total}", lang)
    else:
        head = t("Architecture decision", "قرار معماري", lang)
    return f"🏗️ *{head} · {label}*" if label else f"🏗️ *{head}*"


def lost_notice(lang: str) -> str:
    return t("⚠️ Your earlier answer didn't reach me — please answer again.",
             "⚠️ جوابك السابق ما وصل، جاوب مرة تانية.", lang)


def compose(head: str, notice: str, body: str) -> str:
    """The whole main card: header, optional ONE notice line, the body. PURE."""
    notice = " ".join((notice or "").split())
    return "\n".join([head] + ([notice] if notice else []) + ["", (body or "").strip()]).strip()


def card_text(item: dict, *, label: str, repos: list, owner_lines: list, lang: str,
              guidance: str = "", target: str = "", stage: str = "plan",
              recommendation: str = "", cf: Optional[list] = None,
              scope: Optional[list] = None, unknown: Optional[list] = None) -> str:
    """The main card body (no header) in ONE language. PURE. (label / guidance
    / target / recommendation are kept for callers; they go to details_text.)"""
    return render_body(main_parts(item, repos=repos, owner_lines=owner_lines, lang=lang,
                                  stage=stage, cf=cf, scope=scope, unknown=unknown), lang)


def repo_line_full(r: dict, lang: str) -> str:
    if r.get("sheet"):
        name = r.get("name") or "?"
        return "• " + t(f"{name}: {r['sheet']} (per your project sheet — not visible in the code)",
                        f"{name}: {r['sheet']} (حسب ورقة المشروع — مش باين بالكود)", lang)
    return repo_line(r, lang)


def details_text(item: dict, *, label: str, repos: list, owner_lines: list, lang: str,
                 guidance: str = "", target: str = "", stage: str = "plan",
                 recommendation: str = "", cf: Optional[list] = None,
                 scope: Optional[list] = None, unknown: Optional[list] = None) -> str:
    """🔎 Details — the full context behind the short card (paginated by the
    caller). Quotes and the plan's text stay as written. PURE."""
    cf, scope, unknown = cf or [], scope or [], unknown or []
    out = [f"*{label}*"]
    if stage == "kickoff":
        out.append(t("Asked now, before I look at the existing code or draft the plan.",
                     "عم اسألك هلّق، قبل ما جرد الكود الموجود أو جهّز الخطة.", lang))
    if recommendation:
        out += ["", t("💡 *My full recommendation:*", "💡 *التوصية كاملة:*", lang),
                strip_markers(recommendation)
                + (t(f" (for {target})", f" (لـ{target})", lang) if target else "")]
    if repos:
        out += ["", t("📦 *Repos in this project:*", "📦 *الريبوهات بهالمشروع:*", lang)]
        out += [repo_line_full(r, lang) for r in repos]
    said = owner_relevant(owner_lines, item.get("cat") or "", repos)
    if said:
        out += ["", t("📝 *From your project sheet:*", "📝 *من ورقة المشروع:*", lang)]
        out += [f"• «{x[:400]}»" for x in said]
    texts = [x for x in item.get("texts") or [] if x]
    if texts and stage != "kickoff":
        out += ["", t("💬 *The plan's proposal (original text):*",
                      "💬 *اقتراح الخطة (النص الأصلي):*", lang)]
        out += [f"• {strip_markers(x)[:600]}" for x in texts[:3]]
    ev = [strip_markers(e) for e in item.get("evidence") or [] if e]
    if ev:
        out += ["", t("🔍 *Why the plan proposed it:*", "🔍 *ليش اقترحتها الخطة:*", lang)]
        out += [f"• {e[:300]}" for e in ev[:4]]
    if guidance:
        out += ["", t("🧭 *Your workspace guidance:*", "🧭 *إرشادات مساحتك:*", lang),
                strip_markers(guidance)[:800]]
    unk = [u for u in unknown if not any(r.get("name") == u and r.get("sheet") for r in repos)]
    notes = conflict_lines(cf, scope, unk, lang)
    if notes:
        out += ["", t("⚠️ *Everything I noticed:*", "⚠️ *كل الملاحظات:*", lang)] + notes
    return bidi("\n".join(out).strip(), lang)


# ── checks shared by the LLM summary and the tests ───────────────────────

_LATIN_WORD = re.compile(r"[A-Za-z][A-Za-z0-9'’.+#-]*")


def latin_runs(text: str, allowed: Iterable[str] = ()) -> list:
    """Runs of 3+ consecutive Latin words (an English sentence) left in a text
    once tech names / repo names / 'UTC' are removed. PURE."""
    s = text or ""
    for a in sorted({*(n for n, _, _ in TECH), *(allowed or ()), "UTC", "C# (ASP.NET Core)"},
                    key=len, reverse=True):
        if a:
            s = re.sub(re.escape(a), " ", s, flags=re.I)
    out = []
    for seg in re.split(r"[^A-Za-z0-9'’.+#\s-]+", s):
        words = _LATIN_WORD.findall(seg)
        if len(words) >= 3:
            out.append(" ".join(words))
    return out


def ok_sentence(s: str, lang: str, allowed: Iterable[str] = (), n: int = 220) -> bool:
    """A generated card sentence is usable: one line, short, no markers / paths
    / ids, Arabic when the card is Arabic. PURE."""
    s = (s or "").strip()
    if not s or len(s) > n or "\n" in s:
        return False
    if re.search(r"\[\s*vibe|§|\.md\b|ini_[0-9a-f]|REASONING", s, re.I):
        return False
    if (lang or "en").startswith("ar"):
        return bool(re.search(r"[\u0600-\u06ff]", s)) and not latin_runs(s, allowed)
    return True
