"""initiatives/start_check.py — start right: what EXISTS and what the customer's
own rules SAY, decided before the project sheet and the plan.

Owner audit 2026-10-29 (Acme Funnels, ACME-FUNNELS-FORENSICS §1, §5.1):
the kickoff proposed building a funnel builder in two EMPTY repos while the
Main App already had one (~33 funnel components under
views/admin/funnel-builder) and Backend V1 a 60+-route funnel API; the
workspace's own REASONING.md §4 item 4 said exactly "don't scaffold into
FunnelsBack / Funnels Front". Squad's challenge about it was never answered, the
sheet was approved 50 s later, and the owner's later «reuse» answer bound only
the data storage — never the UI or the features.

Two checks, both answered on ONE card at a time (question_queue), both binding:

  6. EXISTING CAPABILITY — the tenant's indexed repos (project_atlas) are
     searched for the requested capability (the request's nouns). Substantial
     existing code (components / UI routes / endpoints / files) → ONE blocking
     card «♻️ نطوّر الموجود ولا نبني جديد؟» listing what exists (repo, area,
     counts, key paths). The sheet is not drafted (and can't be approved) and
     the plan is not drafted (and can't be approved) until it is answered.
     The answer is a binding decision: ♻️ / ➕ → every UI, feature and storage
     step of the plan for that capability must land in the repos that have it
     (plan validation + approve_plan + the check-in split); 🆕 → recorded as
     the decision-maker's explicit choice.

  7. GUIDANCE RULES — the customer's guidance files (workspace REASONING.md /
     CLAUDE.md / AGENTS.md, the project files, and REASONING / AGENTS / CLAUDE
     / CONTRIBUTING / rules docs in the indexed repos) become extracted rules
     ("REASONING.md §4.4"). A sheet or plan item that does what a rule forbids
     → its own card (📏, ✅ follow the rule / ✏️ the owner's exception). The
     sheet / plan is held until every conflict is resolved; a plan that still
     conflicts with a rule the owner chose to follow fails validation.

Cards are architecture questions (subject_kind 'architecture', subject_key
'start:<cat>') so the existing queue, the 24h escalation, the buttons
(♻️ / ➕ / 🆕 via the reuse kind, ✅ / ✏️ via the arch kind) and the binding
lines (architecture.answered) all apply. After the last answer the kickoff
redrafts the sheet with the decisions (resume_kickoff) or the plan is
redrafted (follow_up).

PURE functions are unit-tested; DB readers never raise.
"""
from __future__ import annotations

import asyncio
import hashlib
import re
from collections import Counter
from typing import Iterable, Optional

from observability.logging import get_logger

log = get_logger(__name__)

SUBJECT = "architecture"
DTYPE = "technical_approach"
PREFIX = "start:"
CAP_PREFIX = "reuse_"          # the capability card rides the ♻️ / ➕ / 🆕 reuse kind
RULE_PREFIX = "rule_"
MIN_COMPONENTS = 5
MIN_UI_ROUTES = 3
MIN_ENDPOINTS = 5
MIN_FILES = 15
MAX_REPOS_ON_CARD = 4
MAX_KEY_PATHS = 5
_STMT_TIMEOUT = "4s"


def enabled() -> bool:
    """projects-start-check (default on) — off = the old flow."""
    return True


def _t(en: str, ar: str, lang: str) -> str:
    return ar if (lang or "en").startswith("ar") else en


# ── words (PURE) ─────────────────────────────────────────────────────────

_AR_TERMS = {
    "واجهة": "ui", "الواجهة": "ui", "واجهات": "ui", "شاشة": "ui", "شاشات": "ui", "صفحة": "page",
    "صفحات": "page", "الصفحات": "page", "بيانات": "data", "جدول": "table", "جداول": "table",
    "نهاية": "endpoint", "نهايات": "endpoint", "خطوة": "step", "خطوات": "step",
    "تسجيل": "login", "منشئ": "builder", "محرر": "editor",
}
_STOP = frozenset((
    "the", "and", "for", "with", "from", "into", "that", "this", "their", "them", "they", "are",
    "was", "were", "has", "have", "had", "not", "but", "its", "you", "your", "our", "any",
    "all", "only", "also", "then", "than", "when", "what", "which", "who", "how", "why", "where",
    "real", "names", "name", "match", "because", "empty", "unconfirmed",
    "purpose", "first", "before", "after", "each", "every", "one", "two", "new", "use", "used",
    "using", "via", "per", "still", "just", "same", "other", "own", "make", "made", "does",
    "don", "never", "always", "must", "should", "will", "can", "may", "might", "verify",
))
_BUILD_RX = re.compile(
    r"(\b(build\w*|built|scaffold\w*|creat\w*|add(s|ed|ing)?|implement\w*|put(s|ting)?|"
    r"introduc\w*|develop\w*|set ?up|wire|new)\b|بناء|البناء|يبنى|يُبنى|نبني|يبني|ابني|إنشاء|"
    r"انشاء|ننشئ|إضافة|اضافة|نضيف|يضيف|أضف|اضف|إعداد|اعداد|تنفيذ|ينفذ|ننفذ|تطوير|نطور|نطوّر|"
    r"جديد|جديدة)", re.I)
_REMOVE_RX = re.compile(r"(\b(delet\w*|remov\w*|drop\w*|clean ?up)\b|حذف|إزالة|ازالة|نشيل|تنظيف)",
                        re.I)
_UI_RX = re.compile(r"(\b(ui|page|screen|component|dialog|form|button|view|front\w*|angular|"
                    r"react|builder|editor|canvas|layout)s?\b|واجهة|الواجهة|صفحة|شاشة)", re.I)
_API_RX = re.compile(r"(\b(api|endpoint|route|controller|service|proxy|client|handler|"
                     r"backend|server)s?\b|نهاية|نهايات)", re.I)
_TEST_PATH = re.compile(r"(\.spec\.|\.test\.|/tests?/|/__tests__/|\.md$|/docs?/|\.json$|"
                        r"\.snap$|/e2e/|/fixtures?/|/mocks?/|\.Tests?/)", re.I)
_COMPONENT_PATH = re.compile(r"(\.component\.(ts|html)$|/components?/[^/]+\.(tsx|jsx|vue)$|"
                             r"\.(tsx|vue)$)", re.I)


def _split(name: str) -> list:
    from initiatives.entities import split_words  # noqa: PLC0415
    return split_words(name)


def _singular(w: str) -> str:
    from initiatives.entities import singular  # noqa: PLC0415
    return singular(w)


def terms(text: str, *, drop: Iterable[str] = ()) -> Counter:
    """Meaningful words of free text (English split + mapped Arabic), singular.
    drop = words to ignore (repo-name words). PURE."""
    from initiatives.entities import _AR_NOUNS  # noqa: PLC0415
    skip = set(drop or ())
    out: Counter = Counter()
    for w in re.findall(r"[A-Za-z][A-Za-z0-9_'-]{1,}", text or ""):
        for p in _split(w):
            s = _singular(p)
            if len(s) >= 3 and not s.isdigit() and s not in _STOP and s not in skip \
                    and p not in skip:
                out[s] += 1
    for w in re.findall(r"[\u0600-\u06ff]{2,}", text or ""):
        en = _AR_NOUNS.get(w) or _AR_TERMS.get(w)
        if en and en not in skip:
            out[en] += 1
    return out


def repo_words(repos: Iterable[dict]) -> set:
    """Words that only NAME a repo ('funnel', 'back', 'front' …). PURE."""
    out: set = set()
    for r in repos or []:
        for w in _split(r.get("name") or ""):
            out.add(w)
            out.add(_singular(w))
        for gh in r.get("github") or []:
            for w in _split(str(gh).split("/")[-1]):
                out.add(w)
                out.add(_singular(w))
    return out


def _tenant_common(repos: list) -> set:
    """Words in MORE than half of the tenant's repo names (and ≥ 3 of them) — the
    company name ('acme'), never a capability. PURE."""
    cnt: Counter = Counter()
    for r in repos or []:
        cnt.update({_singular(w) for w in _split(r.get("name") or "")})
    n = len(list(repos or []))
    return {w for w, c in cnt.items() if c >= 3 and c * 2 > n}


_NOT_A_CAPABILITY = frozenset(("ui", "data", "table", "endpoint", "step", "login", "page",
                               "builder", "editor", "magic", "block", "result", "best", "owner",
                               "academy", "user", "customer", "client", "system", "design"))


def capability_nouns(texts: Iterable[str], repos: list, *, limit: int = 3) -> list:
    """The capability the request is about: its most frequent nouns (tenant-wide
    words such as the company name dropped). PURE."""
    from initiatives.entities import GENERIC  # noqa: PLC0415
    common = _tenant_common(repos)
    cnt: Counter = Counter()
    for t in texts:
        for w, n in terms(t, drop=common).items():
            if w in GENERIC or w in _NOT_A_CAPABILITY:
                continue
            cnt[w] += n
    if not cnt:
        return []
    top = cnt.most_common()
    best = top[0][1]
    return [w for w, n in top if n >= max(2, (best + 1) // 2) or w == top[0][0]][:limit]


# ── 6. existing capability (PURE core) ───────────────────────────────────

def _strip_repo_prefix(path: str, rwords: set) -> str:
    """'FunnelsBack.Api/Funnels/X.cs' → 'Funnels/X.cs' for repo FunnelsBack: a
    folder named after the repo never makes a file 'about' the capability."""
    parts = (path or "").replace("\\", "/").split("/")
    keep = []
    for p in parts[:-1]:
        ws = {_singular(w) for w in _split(p)}
        if ws and ws <= (rwords | {"api", "app", "src", "web"}):
            continue
        keep.append(p)
    return "/".join(keep + parts[-1:])


def _hit(text: str, term: str) -> bool:
    low = (text or "").lower()
    if term in {_singular(w) for w in _split(text or "")}:
        return True
    return term in low.replace("-", "").replace("_", "")


def _area(paths: list) -> str:
    """The folder most matching files live in (2–5 segments)."""
    cnt: Counter = Counter()
    for p in paths:
        segs = p.split("/")[:-1]
        for n in range(min(len(segs), 5), 1, -1):
            cnt["/".join(segs[:n])] += 1
    if not cnt:
        return ""
    best = max(cnt.values())
    cands = [k for k, v in cnt.items() if v >= max(2, (best + 1) // 2)]
    return max(cands, key=lambda k: (cnt[k] >= best * 0.8, k.count("/"), cnt[k])) if cands else ""


def summarize_repo(name: str, rows: list, term: str, *, rwords: set = frozenset()) -> dict:
    """One repo's existing code for a capability term from its atlas rows
    [{kind, name, file_path}]. PURE."""
    files, comps, eps, routes, tables = set(), set(), [], [], []
    for r in rows or []:
        kind, nm, fp = r.get("kind"), str(r.get("name") or ""), str(r.get("file_path") or "")
        rel = _strip_repo_prefix(fp, rwords)
        if kind == "endpoint":
            if _hit(nm, term) or _hit(rel, term):
                eps.append({"name": nm, "file": fp})
            continue
        if kind == "route":
            if _hit(nm, term) or _hit(rel, term):
                routes.append({"name": nm, "file": fp})
            continue
        if kind == "db_table":
            if _hit(nm, term):
                tables.append(nm)
            continue
        if not _hit(rel, term) or _TEST_PATH.search(fp):
            continue
        files.add(fp)
        if _COMPONENT_PATH.search(fp):
            comps.add(re.sub(r"\.(ts|html|scss|css)$", "", fp))
    comp_paths = sorted({p for p in files if _COMPONENT_PATH.search(p) and p.endswith(
        (".ts", ".tsx", ".vue", ".jsx"))})
    area = _area(comp_paths or sorted(files))
    key: list = []

    def _add(paths: Iterable[str], n: int) -> None:
        for p in paths:
            if len(key) >= n:
                return
            if p and "…" not in p and p not in key:
                key.append(p)
    _add([p for p in comp_paths if not area or p.startswith(area)], MAX_KEY_PATHS - 2)
    _add([e["file"] for e in eps], len(key) + 2)
    _add([x["file"] for x in routes], len(key) + 1)
    _add(sorted(files), MAX_KEY_PATHS)
    counts = {"files": len(files), "components": len(comps),
              "ui_routes": len({x["name"] for x in routes}),
              "endpoints": len({e["name"] for e in eps}), "tables": len(set(tables))}
    layers = []
    if counts["components"] or counts["ui_routes"]:
        layers.append("ui")
    if counts["endpoints"]:
        layers.append("api")
    if counts["tables"]:
        layers.append("storage")
    substantial = (counts["components"] >= MIN_COMPONENTS or counts["ui_routes"] >= MIN_UI_ROUTES
                   or counts["endpoints"] >= MIN_ENDPOINTS or counts["files"] >= MIN_FILES)
    return {"name": name, "area": area, "counts": counts, "key_paths": key[:MAX_KEY_PATHS],
            "endpoints": sorted({e["name"] for e in eps})[:6], "tables": sorted(set(tables))[:4],
            "ui_routes": sorted({x["name"] for x in routes})[:6],
            "layers": layers, "substantial": substantial}


def summarize(term: str, by_repo: dict, repos: list, *, exclude: Iterable[str] = ()) -> dict:
    """{term, repos (substantial first, by size), substantial} from
    {project_id: rows}. exclude = project ids not to count. PURE."""
    names = {r["project_id"]: r for r in repos or [] if r.get("project_id")}
    skip = set(exclude or ())
    out = []
    for pid, rows in (by_repo or {}).items():
        if pid in skip or pid not in names:
            continue
        rw = repo_words([names[pid]])
        s = summarize_repo(names[pid].get("name") or pid, rows, term, rwords=rw)
        s["project_id"] = pid
        if any(s["counts"].values()):
            out.append(s)
    out.sort(key=lambda s: (not s["substantial"], -(s["counts"]["components"] * 3
                                                    + s["counts"]["endpoints"] * 2
                                                    + s["counts"]["ui_routes"] * 2
                                                    + s["counts"]["files"])))
    return {"term": term, "repos": out, "substantial": any(s["substantial"] for s in out)}


def _counts_line(c: dict, lang: str) -> str:
    parts = []
    lab = {"components": ("component(s)", "component"), "ui_routes": ("UI route(s)", "مسار واجهة"),
           "endpoints": ("API endpoint(s)", "endpoint"), "tables": ("table(s)", "جدول"),
           "files": ("file(s)", "ملف")}
    for k in ("components", "ui_routes", "endpoints", "tables", "files"):
        if c.get(k):
            en, ar = lab[k]
            parts.append(f"{c[k]} {_t(en, ar, lang)}")
    return " · ".join(parts)


def recommend(cap: dict) -> str:
    """extend when what exists has the UI or an API (it IS the product); else reuse. PURE."""
    subs = [r for r in cap.get("repos") or [] if r["substantial"]]
    return "extend" if any("ui" in r["layers"] or "api" in r["layers"] for r in subs) else "reuse"


def capability_card(cap: dict, *, lang: str, stage: str = "kickoff") -> dict:
    """The ♻️ «نطوّر الموجود ولا نبني جديد؟» card: what exists per repo (area,
    counts), key paths in 🔎 details. PURE."""
    noun = cap["term"].replace("_", " ")
    subs = [r for r in cap["repos"] if r["substantial"]][:MAX_REPOS_ON_CARD]
    rec = recommend(cap)
    when_en = "Before I write the project sheet" if stage == "kickoff" else "Before the plan"
    when_ar = "قبل ما أكتب ورقة المشروع" if stage == "kickoff" else "قبل الخطة"
    en = [f"♻️ Extend what exists, or build new? — {noun}",
          f"{noun.title()} already exists in your systems:"]
    ar = ["♻️ نطوّر الموجود ولا نبني جديد؟ — " + noun,
          f"الـ{noun} موجود أصلاً بأنظمتك:"]
    for r in subs:
        area = f" — {r['area']}" if r.get("area") else ""
        en.append(f"• {r['name']}{area}: {_counts_line(r['counts'], 'en')}")
        ar.append(f"• {r['name']}{area}: {_counts_line(r['counts'], 'ar')}")
    rec_en = {"extend": "➕ extend what exists (it is already the product)",
              "reuse": "♻️ use what exists"}[rec]
    rec_ar = {"extend": "➕ نطوّر الموجود (هو أصلاً المنتج)", "reuse": "♻️ نستعمل الموجود"}[rec]
    en += [f"💡 My recommendation: {rec_en} — building a second one duplicates working code.",
           f"{when_en} I need this decision; it binds the UI, the features and the data."]
    ar += [f"💡 توصيتي: {rec_ar} — بناء نسخة تانية بيكرّر شي شغّال.",
           f"{when_ar} لازم هالقرار؛ وهو ملزم للواجهة والميزات والبيانات."]
    det_en, det_ar = [f"♻️ {noun} — what the code index has:"], [f"♻️ {noun} — شو لقيت بالكود:"]
    for r in cap["repos"][:6]:
        det_en.append(f"{r['name']} ({_counts_line(r['counts'], 'en')})")
        det_ar.append(f"{r['name']} ({_counts_line(r['counts'], 'ar')})")
        for p in r["key_paths"]:
            det_en.append(f"  · {p}")
            det_ar.append(f"  · {p}")
        if r.get("ui_routes"):
            det_en.append("  · UI routes: " + ", ".join(r["ui_routes"][:4]))
            det_ar.append("  · مسارات الواجهة: " + ", ".join(r["ui_routes"][:4]))
        if r.get("endpoints"):
            det_en.append("  · e.g. " + ", ".join(r["endpoints"][:4]))
            det_ar.append("  · مثلاً " + ", ".join(r["endpoints"][:4]))
    return {"en": "\n".join(en), "ar": "\n".join(ar), "label_en": f"♻️ {noun.title()}",
            "label_ar": f"♻️ {noun}", "details_en": "\n".join(det_en),
            "details_ar": "\n".join(det_ar), "recommended": rec, "lang": lang}


def capability_snapshot(cap: dict, c: dict, *, stage: str) -> dict:
    from initiatives import entities as ent  # noqa: PLC0415
    noun = cap["term"]
    subs = [r for r in cap["repos"] if r["substantial"]]
    repos = [r["name"] for r in subs]
    layers = {"ui": [r["name"] for r in subs if "ui" in r["layers"]],
              "api": [r["name"] for r in subs if "api" in r["layers"]],
              "storage": [r["name"] for r in cap["repos"] if "storage" in r["layers"]]}
    slim = {"term": noun, "repos": [{k: r.get(k) for k in ("name", "area", "counts", "key_paths",
                                                            "layers", "substantial", "endpoints",
                                                            "ui_routes")}
                                    for r in cap["repos"][:6]]}
    allowed = [r["name"] for r in cap["repos"]]   # every repo that already has some of it
    return {"arch": {"cat": CAP_PREFIX + noun, "texts": [c["en"]], "evidence": [], "idx": [],
                     "forced": False, "stage": stage,
                     "recommended": ent.choice_sentence(noun, c["recommended"], repos),
                     "reuse": {"noun": noun, "repos": repos, "specs": [], "read_only": False,
                               "recommended": c["recommended"]},
                     "start": {"kind": "capability", "layers": layers, "allowed": allowed,
                               "capability": slim}},
            "reuse": {"noun": noun, "repos": repos},
            "q": {"en": c["en"][:6000], "ar": c["ar"][:6000], "lang": c["lang"], "v": 2,
                  "label_en": c["label_en"], "label_ar": c["label_ar"],
                  "details_en": c["details_en"][:12000], "details_ar": c["details_ar"][:12000]}}


# ── 7. guidance rules (PURE core) ────────────────────────────────────────

GUIDANCE_FILE_RX = re.compile(
    r"(^|/)((REASONING|AGENTS|CLAUDE|CONTRIBUTING|CONVENTIONS?|RULES|GUIDELINES)"
    r"[^/]*\.md|\.(cursorrules|windsurfrules))$|(^|/)(docs/rules|\.cursor/rules)/", re.I)
_RULE_SECTION_RX = re.compile(r"(mistake|avoid|rule|don'?t|do not|never|convention|guideline|"
                              r"boundar|constraint|forbid|أخطاء|قواعد|ممنوع|تجنب)", re.I)
_FORBID_LINE_RX = re.compile(r"(\b(never|do not|don'?t|must not|mustn'?t|avoid|forbidden)\b|"
                             r"ممنوع|لا تبني|لا تضيف|تجنّب|تجنب)", re.I)
_ITEM_RX = re.compile(r"^\s{0,3}(?:(\d{1,2})[.)]|[-*•])\s+(.+)$")
_SEC_NUM_RX = re.compile(r"^\s*(\d{1,2})[.)]?\s")


def _sections(text: str) -> list:
    from initiatives.vibe import sections  # noqa: PLC0415
    return sections(text)


def vibe_block_sources(block: str) -> list:
    """The kickoff's saved guidance block ('[vibe: workspace/REASONING.md § 4. …]'
    + body) back into [(label, text)] — what the kickoff actually read. PURE."""
    out, cur, buf = [], None, []
    for line in (block or "").splitlines():
        m = re.match(r"^\[vibe:\s*(.+?)\s*§\s*(.+?)\]\s*$", line)
        if m:
            if cur:
                out.append(cur + ("\n".join(buf),))
            cur, buf = (m.group(1), m.group(2)), []
        else:
            buf.append(line)
    if cur:
        out.append(cur + ("\n".join(buf),))
    by_file: dict = {}
    for label, head, body in out:
        by_file.setdefault(label, []).append(f"## {head}\n{body}")
    return [(label, "\n\n".join(parts)) for label, parts in by_file.items()]


def extract_rules(sources: Iterable[tuple]) -> list:
    """[(label, text)] → [{id, label, file, section, n, text, head}]. A rule =
    a list item of a rules / mistakes / don'ts section, or a list item with an
    explicit prohibition. The same rule from two copies of a file counts once
    (the first source wins). PURE."""
    rules, seen = [], set()
    for label, text in sources or []:
        fname = str(label).rsplit("/", 1)[-1]
        for head, body in _sections(text):
            sm = _SEC_NUM_RX.match(head or "")
            secn = sm.group(1) if sm else ""
            rules_sec = bool(_RULE_SECTION_RX.search(head or ""))
            for line in body.splitlines():
                m = _ITEM_RX.match(line)
                if not m:
                    continue
                n, txt = m.group(1) or "", m.group(2).strip()
                if len(txt) < 20 or not (rules_sec or _FORBID_LINE_RX.search(txt)):
                    continue
                bold = re.match(r"^\*\*(.+?)\*\*", txt)
                head_txt = bold.group(1) if bold else re.split(r"(?<=[.!؟?])\s|\s—\s", txt,
                                                               maxsplit=1)[0]
                clean = re.sub(r"\*\*", "", txt)
                key = re.sub(r"\W+", " ", clean.lower())[:160]
                if key in seen:
                    continue
                seen.add(key)
                ref = f"§{secn}.{n}" if secn and n else (f"§{secn}" if secn else f"§ {head[:40]}")
                rid = re.sub(r"[^a-z0-9]+", "_", f"{fname}_{secn or head[:24]}_{n or len(rules)}"
                             .lower()).strip("_")[:48] + "_" + hashlib.sha1(
                                 key.encode()).hexdigest()[:6]
                rules.append({"id": rid, "label": f"{fname} {ref}", "file": str(label),
                              "section": head, "n": n, "text": clean[:500],
                              "head": head_txt.strip()[:200]})
    return rules


_HEAD_VERB_RX = re.compile(r"\b(scaffold\w*|add(ing)?|put(ting)?|creat\w*|build\w*|"
                           r"duplicat\w*|introduc\w*|writ\w*)\b", re.I)
_HEAD_DROP = frozenset(("scaffolding", "scaffold", "adding", "putting", "creating", "building",
                        "duplicating", "introducing", "writing", "treating", "logic", "code",
                        "anything", "thing", "feature", "features"))


def _head_parts(rule: dict, repos: list) -> tuple:
    """(repos the forbidden action targets, what it is about, is it a build). PURE."""
    from initiatives.kickoff_context import detect  # noqa: PLC0415
    head = rule.get("head") or ""
    subj = detect(head, repos)
    rw = repo_words(subj)
    obj = set(terms(head, drop=rw | _tenant_common(repos))) - _HEAD_DROP
    obj = {w for w in obj if w not in {_singular(x) for x in _HEAD_DROP}}
    return subj, obj, bool(_HEAD_VERB_RX.search(head))


def item_conflicts(rule: dict, item_text: str, item_repos: list, repos: list) -> bool:
    """Does one sheet / plan item do what a forbid-rule's head says? The item
    targets a repo the rule names AND builds AND (the rule names no object, or
    the item is about that object). PURE."""
    subj, obj, builds = _head_parts(rule, repos)
    if not subj or not builds:
        return False
    sid = {r["project_id"] for r in subj}
    hit = [r for r in item_repos if r.get("project_id") in sid]
    if not hit or not _BUILD_RX.search(item_text or ""):
        return False
    if not obj:
        return True
    words = set(terms(item_text, drop=repo_words(hit) | _tenant_common(repos)))
    if _UI_RX.search(item_text or ""):
        words.add("ui")
    if _API_RX.search(item_text or ""):
        words |= {"endpoint", "api", "server"}
    return bool(obj & words)


def sheet_items(charter: dict) -> list:
    """The sheet lines that say what will be built (scope in, decisions, the
    summary) — not risks / scope out. PURE."""
    out = []
    for k in ("scope_in", "decisions"):
        for x in charter.get(k) or []:
            t = str(x.get("text") if isinstance(x, dict) else x or "").strip()
            if t:
                out.append(t)
    if charter.get("summary"):
        out.append(str(charter["summary"]))
    return out


def conflicts(rules: list, items: list, repos: list) -> list:
    """[{rule, item}] — the first conflicting item per rule. items = texts or
    plan specs {title, brief, repo}. PURE."""
    from initiatives.kickoff_context import detect  # noqa: PLC0415
    by_name = {(r.get("name") or "").lower(): r for r in repos}
    out = []
    for rule in rules:
        for it in items:
            if isinstance(it, str):
                txt, ir = it, detect(it, repos)
            else:
                txt = f"{it.get('title') or ''}\n{it.get('brief') or ''}"
                ir = detect(txt, repos)
                if it.get("repo"):
                    r0 = by_name.get(str(it["repo"]).lower()) or next(
                        iter(detect(str(it["repo"]), repos)), None)
                    if r0:
                        ir = [r0] + [r for r in ir if r is not r0]
            if item_conflicts(rule, txt, ir, repos):
                out.append({"rule": rule, "item": " ".join(txt.split())[:400]})
                break
    return out


def rule_card(cf: dict, *, lang: str, stage: str) -> dict:
    """The 📏 card: the rule, what the sheet / plan says, the recommendation. PURE."""
    r = cf["rule"]
    what_en = "The project sheet says" if stage == "kickoff" else "The plan says"
    what_ar = "ورقة المشروع بتقول" if stage == "kickoff" else "الخطة بتقول"
    en = [f"📏 This goes against a rule in your own guidance ({r['label']})",
          f"The rule: «{r['text'][:300]}»", f"{what_en}: «{cf['item'][:220]}»",
          "💡 My recommendation: follow the rule — ✅ OK rewrites it to match; ✏️ Change = "
          "your exception and why."]
    ar = [f"📏 هاد بيخالف قاعدة من ملفات الإرشاد عندك ({r['label']})",
          f"القاعدة: «{r['text'][:300]}»", f"{what_ar}: «{cf['item'][:220]}»",
          "💡 توصيتي: نلتزم بالقاعدة — ✅ موافق بنعيد الكتابة لتطابقها؛ ✏️ غيّر = استثناءك وسببه."]
    det = f"{r['file']} § {r['section']}\n\n{r['text']}"
    return {"en": "\n".join(en), "ar": "\n".join(ar), "label_en": f"📏 {r['label']}",
            "label_ar": f"📏 {r['label']}", "details_en": det, "details_ar": det, "lang": lang}


def rule_snapshot(cf: dict, c: dict, *, stage: str, version: str = "") -> dict:
    r = cf["rule"]
    rec = f"Follow the customer's rule {r['label']}: {r['text'][:300]}"
    return {"arch": {"cat": RULE_PREFIX + r["id"] + (f"_v{version}" if version else ""),
                     "texts": [c["en"]], "evidence": [r["label"]], "idx": [], "forced": False,
                     "stage": stage, "recommended": rec[:600],
                     "start": {"kind": "rule", "rule": r, "item": cf["item"][:400]}},
            "q": {"en": c["en"][:6000], "ar": c["ar"][:6000], "lang": c["lang"], "v": 2,
                  "label_en": c["label_en"], "label_ar": c["label_ar"],
                  "details_en": c["details_en"][:12000], "details_ar": c["details_ar"][:12000]}}


# ── binding decisions (PURE) ─────────────────────────────────────────────

def binding_from(rows: list) -> dict:
    """{capability: {noun, choice, repos, layers, id} | None, rules: {rule_id:
    {resolution follow|exception, rule, id, answer}}} from the ANSWERED start
    rows (decision_log, status active). PURE."""
    from initiatives import architecture  # noqa: PLC0415
    from initiatives import entities as ent  # noqa: PLC0415
    cap, rules = None, {}
    for r in rows or []:
        snap = r.get("raci_snapshot") or {}
        arch = snap.get("arch") or {}
        st = arch.get("start") or {}
        ans = str(r.get("outcome") or "")
        ans = ans[len("answer: "):] if ans.startswith("answer: ") else ans
        if st.get("kind") == "capability":
            reuse = arch.get("reuse") or {}
            choice = arch.get("choice") or reuse.get("choice") or ent.choice_of(ans) \
                or ("extend" if architecture.accepted(ans) else "")
            cap = {"noun": reuse.get("noun") or str(arch.get("cat", ""))[len(CAP_PREFIX):],
                   "choice": choice or "text", "answer": ans[:400],
                   "repos": reuse.get("repos") or [], "layers": st.get("layers") or {},
                   "allowed": st.get("allowed") or reuse.get("repos") or [],
                   "id": int(r.get("id") or 0)}
        elif st.get("kind") == "rule":
            rule = st.get("rule") or {}
            ok = snap.get("arch_accepted")
            ok = architecture.accepted(ans) if ok is None else bool(ok)
            rules[rule.get("id") or arch.get("cat")] = {
                "resolution": "follow" if ok else "exception", "rule": rule,
                "answer": ans[:400], "id": int(r.get("id") or 0)}
    return {"capability": cap, "rules": rules}


def binding_lines(bind: dict, lang: str = "en") -> list:
    """The decision lines the sheet / plan / briefs follow. PURE."""
    from initiatives import entities as ent  # noqa: PLC0415
    out = []
    cap = bind.get("capability")
    if cap:
        if cap["choice"] in ("reuse", "extend", "new"):
            line = ent.choice_sentence(cap["noun"], cap["choice"], cap["repos"])
            if cap["choice"] in ("reuse", "extend"):
                line += (" — this binds the UI, the features AND the data: no second "
                         f"{cap['noun']} UI / API / table in another repo")
        else:
            line = f"{cap['noun']}: {cap['answer']}"
        out.append(_t(f"Binding decision (#{cap['id']}): {line}",
                      f"قرار ملزم (#{cap['id']}): {line}", lang))
    for r in (bind.get("rules") or {}).values():
        lab = r["rule"].get("label") or ""
        if r["resolution"] == "follow":
            out.append(_t(f"Customer rule {lab} applies (decision #{r['id']}): "
                          f"{r['rule'].get('text', '')[:240]}",
                          f"قاعدة الزبون {lab} ملزمة (قرار #{r['id']}): "
                          f"{r['rule'].get('text', '')[:240]}", lang))
        else:
            out.append(_t(f"Owner's exception to rule {lab} (decision #{r['id']}): {r['answer']}",
                          f"استثناء صاحب القرار لقاعدة {lab} (قرار #{r['id']}): {r['answer']}",
                          lang))
    return out


def _spec_layers(sp: dict) -> list:
    from initiatives import design_inherit as di  # noqa: PLC0415
    from initiatives import entities as ent  # noqa: PLC0415
    txt = f"{sp.get('title') or ''}\n{sp.get('brief') or ''}"
    out = []
    if di.is_ui_spec(sp.get("repo") or "", sp.get("title") or "", sp.get("brief") or "") \
            or _UI_RX.search(txt):
        out.append("UI")
    if _API_RX.search(txt) or re.search(r"(back|api|server|service)", sp.get("repo") or "", re.I):
        out.append("a feature/API")
    if ent.creates_storage(txt):
        out.append("storage")
    return out or ["a feature"]


def capability_problems(specs: list, cap: Optional[dict], repos: list) -> list:
    """Plan / check-in errors for the binding capability decision: with ♻️ / ➕
    every step for that capability (UI, feature/API, storage — anything but
    removing a parallel copy) must be in a repo that already has it. PURE."""
    if not cap or cap.get("choice") not in ("reuse", "extend"):
        return []
    noun = cap["noun"]
    allowed = {x.lower() for x in (cap.get("allowed") or []) + (cap.get("repos") or [])}
    if not allowed:
        return []
    errs = []
    for sp in specs or []:
        repo = str(sp.get("repo") or "")
        if not repo or repo.lower() in allowed:
            continue
        txt = f"{sp.get('title') or ''}\n{sp.get('brief') or ''}"
        about = noun in terms(txt) or noun in {_singular(w) for w in _split(repo)}
        if not about or (_REMOVE_RX.search(txt) and not _BUILD_RX.search(txt)):
            continue
        lay = " / ".join(_spec_layers(sp))
        errs.append(f"'{sp.get('title')}' builds {lay} for '{noun}' in {repo}, but the decision-"
                    f"maker decided (#{cap.get('id')}) to {cap['choice']} what exists in "
                    f"{', '.join(cap.get('repos') or [])} — put it there, no parallel copy")
    return errs


def rule_problems(specs: list, bind: dict, repos: list) -> list:
    """Plan errors: a step still doing what a rule the owner chose to FOLLOW
    forbids. PURE."""
    follow = [r["rule"] for r in (bind.get("rules") or {}).values()
              if r["resolution"] == "follow" and r.get("rule")]
    return [f"«{cf['item'][:120]}» goes against the customer's rule {cf['rule']['label']} that "
            f"the decision-maker chose to follow — {cf['rule']['text'][:160]}"
            for cf in conflicts(follow, list(specs or []), repos)]


def plan_specs(plan: dict) -> list:
    return [sp for f in (plan or {}).get("features") or [] for m in f.get("milestones") or []
            for sp in m.get("specs") or []]


def plan_problems(plan: dict, bind: dict, repos: list) -> list:
    specs = plan_specs(plan)
    return capability_problems(specs, bind.get("capability"), repos) + \
        rule_problems(specs, bind, repos)


# ── DB readers (never raise) ─────────────────────────────────────────────

def _db():
    from initiatives import store  # noqa: PLC0415
    return store._db()


def start_rows(tenant_id: str, iid: str, status: Optional[str] = None) -> list:
    from initiatives import store  # noqa: PLC0415
    try:
        sql = ("SELECT id, status, subject_key, outcome, title, raci_snapshot FROM decision_log "
               "WHERE tenant_id = %s AND initiative_id = %s AND subject_kind = %s AND "
               "subject_key LIKE %s")
        args: list = [tenant_id, iid, SUBJECT, PREFIX + "%"]
        if status:
            sql += " AND status = %s"
            args.append(status)
        rows = _db().fetch_all(sql + " ORDER BY id", tuple(args)) or []
        for r in rows:
            r["raci_snapshot"] = store._load(r.get("raci_snapshot")) or {}
        return rows
    except Exception as e:
        log.warning("start_check_rows_failed", initiative_id=iid, error=str(e)[:200])
        return []


def open_for(tenant_id: str, iid: str) -> list:
    return start_rows(tenant_id, iid, "proposed")


def binding(tenant_id: str, iid: str) -> dict:
    return binding_from(start_rows(tenant_id, iid, "active"))


def _asked_keys(tenant_id: str, iid: str) -> set:
    return {str(r.get("subject_key") or "") for r in start_rows(tenant_id, iid)
            if r.get("status") in ("proposed", "active")}


def atlas_rows(tenant_id: str, pids: list, term: str, limit: int = 4000) -> dict:
    """{project_id: [{kind, name, file_path}]} matching the term (read-only,
    bounded). {} on error."""
    out: dict = {}
    if not tenant_id or not pids or not term:
        return out
    try:
        from atlas.db import tenant_cursor  # noqa: PLC0415
        pat = f"%{term}%"
        with tenant_cursor(tenant_id) as cur:
            cur.execute(f"SET LOCAL statement_timeout = '{_STMT_TIMEOUT}'")
            for pid in pids[:12]:
                cur.execute("SELECT kind, name, file_path FROM project_atlas WHERE tenant_id = %s "
                            "AND project_id = %s AND kind IN ('file', 'endpoint', 'route', "
                            "'db_table') AND (name ILIKE %s OR file_path ILIKE %s) LIMIT %s",
                            (tenant_id, pid, pat, pat, int(limit)))
                out[pid] = [dict(r) for r in cur.fetchall() or []]
    except Exception as e:
        log.warning("start_check_atlas_failed", tenant_id=tenant_id, error=str(e)[:200])
    return out


def guidance_sources(tenant_id: str, iid: str, state: Optional[dict] = None) -> list:
    """[(label, text)]: the guidance block the kickoff read (first — it is what
    the sheet was written against), the vibe files (workspace + project), the
    guidance files in the indexed repos (code_index). Never raises."""
    out: list = []
    blk = (state or {}).get("vibe")
    if isinstance(blk, str) and blk:
        out += vibe_block_sources(blk)
    try:
        from initiatives import vibe  # noqa: PLC0415
        out += [(label, text) for label, _w, text in vibe.sources(tenant_id, iid)]
    except Exception as e:
        log.debug("start_check_vibe_failed", error=str(e)[:160])
    try:
        from initiatives import store  # noqa: PLC0415
        names = {r["project_id"]: r["name"] for r in store.tenant_repos(tenant_id)}
        rows = _db().fetch_all(
            "SELECT project_id, file_path, LEFT(content, 40000) AS content FROM code_index "
            "WHERE project_id = ANY(%s) AND file_path ~* %s ORDER BY project_id, file_path "
            "LIMIT 60", (list(names), GUIDANCE_FILE_RX.pattern)) or []
        for r in rows:
            out.append((f"{names.get(r['project_id'], r['project_id'])}/{r['file_path']}",
                        r.get("content") or ""))
    except Exception as e:
        log.debug("start_check_code_guidance_failed", error=str(e)[:160])
    return out


# ── the checks (async, never raise) ──────────────────────────────────────

def _repos_ctx(tenant_id: str) -> list:
    from initiatives import store  # noqa: PLC0415
    try:
        return store.tenant_repos(tenant_id)
    except Exception as e:
        log.debug("start_check_repos_failed", error=str(e)[:160])
        return []


def request_texts(ini: dict, charter: Optional[dict], state: Optional[dict]) -> list:
    ch = charter or {}
    st = state or {}
    texts = [ini.get("name") or "", ini.get("goal") or "", ch.get("goal") or "",
             " ".join(str(x) for x in ch.get("scope_in") or []),
             str((st.get("slots") or {}).get("goal") or "")]
    texts += [t.get("text") or "" for t in (st.get("turns") or []) if t.get("role") == "user"][:3]
    return [t for t in texts if t]


def capability_for(tenant_id: str, ini: dict, charter: Optional[dict] = None,
                   state: Optional[dict] = None, *, exclude: Iterable[str] = (),
                   fetch=None) -> Optional[dict]:
    """The biggest substantial existing capability of the request (None = nothing
    substantial). fetch = atlas_rows (replays pass a snapshot reader). Sync,
    read-only, never raises."""
    try:
        repos = _repos_ctx(tenant_id)
        nouns = capability_nouns(request_texts(ini, charter, state), repos)
        best = None
        for n in nouns:
            rows = (fetch or atlas_rows)(tenant_id, [r["project_id"] for r in repos], n)
            cap = summarize(n, rows, repos, exclude=exclude)
            if cap["substantial"] and (best is None or len(cap["repos"]) > len(best["repos"])):
                best = cap
        return best
    except Exception as e:
        log.warning("start_check_capability_failed", initiative_id=ini.get("id"),
                    error=str(e)[:200])
        return None


async def _ask(tenant_id: str, ini: dict, items: list, *, lang: str) -> list:
    """items = [(key, question_en, question_ar, snapshot)] → one card at a time."""
    from initiatives import approvals, question_queue  # noqa: PLC0415
    asked = []
    for key, en, ar, snap in items:
        did = await approvals.ask_open_question(
            tenant_id=tenant_id, initiative=ini, question=en, decision_type=DTYPE,
            asked_by="squad", lang=lang, subject_kind=SUBJECT, subject_key=key, question_ar=ar,
            snapshot_extra=snap, hold=True)
        asked.append(did)
    if asked:
        await question_queue.advance(tenant_id, ini["id"])
    return asked


def pending_items(*, ini: dict, charter: dict, state: Optional[dict], stage: str, lang: str,
                  plan: Optional[dict], keys: set, bind: dict, repos: list, rules: list,
                  cap: Optional[dict]) -> tuple:
    """PURE: the cards still to ask [(key, en, ar, snapshot)] + the conflicts."""
    items: list = []
    if cap and not bind.get("capability") and not any(
            k.startswith(PREFIX + CAP_PREFIX) for k in keys):
        c = capability_card(cap, lang=lang, stage=stage)
        items.append((f"{PREFIX}{CAP_PREFIX}{cap['term']}", c["en"], c["ar"],
                      capability_snapshot(cap, c, stage=stage)))
    on_sheet = stage == "kickoff" or not plan
    targets = sheet_items(charter) if on_sheet else plan_specs(plan or {})
    version = str(charter.get("version") or "") if on_sheet else \
        str((plan or {}).get("_decision_id") or "")
    found = []
    for cf in conflicts(rules, targets, repos):
        res = (bind.get("rules") or {}).get(cf["rule"]["id"])
        if res and res["resolution"] == "exception":
            continue            # the owner already made an exception for this rule
        key, ver = f"{PREFIX}{RULE_PREFIX}{cf['rule']['id']}", ""
        if res:                 # chose to follow, and the new text still breaks it → ask again
            ver = f"{'s' if on_sheet else 'p'}{version or 'x'}"
            key = f"{key}_v{ver}"
        if key in keys:
            continue
        found.append(cf)
        c = rule_card(cf, lang=lang, stage="kickoff" if on_sheet else "plan")
        items.append((key, c["en"], c["ar"], rule_snapshot(cf, c, stage=stage, version=ver)))
    return items, found


async def gate(tenant_id: str, ini: dict, *, charter: dict, state: Optional[dict] = None,
               stage: str = "kickoff", lang: str = "en", plan: Optional[dict] = None,
               exclude: Iterable[str] = (), announce=None) -> dict:
    """The start check for a sheet (stage 'kickoff') or a plan ('plan'):
    {held, asked, open, capability, conflicts}. held = the sheet / plan must
    wait (a card was asked, or one is still open). Never raises."""
    out: dict = {"held": False, "asked": [], "open": [], "capability": None, "conflicts": []}
    iid = ini["id"]
    try:
        still = await asyncio.to_thread(open_for, tenant_id, iid)
        if still:
            out.update(held=True, open=[int(r["id"]) for r in still])
            return out
        keys = await asyncio.to_thread(_asked_keys, tenant_id, iid)
        bind = await asyncio.to_thread(binding, tenant_id, iid)
        cap = None
        if stage == "kickoff" or not plan:
            if not bind.get("capability") and not any(k.startswith(PREFIX + CAP_PREFIX)
                                                      for k in keys):
                cap = await asyncio.to_thread(capability_for, tenant_id, ini, charter, state,
                                              exclude=exclude)
        out["capability"] = cap
        repos = await asyncio.to_thread(_repos_ctx, tenant_id)
        rules = extract_rules(await asyncio.to_thread(guidance_sources, tenant_id, iid, state))
        items, found = pending_items(ini=ini, charter=charter, state=state, stage=stage,
                                     lang=lang, plan=plan, keys=keys, bind=bind, repos=repos,
                                     rules=rules, cap=cap)
        out["conflicts"] = found
        if items:
            if announce:        # the lead line goes out BEFORE the card (one thing on screen)
                await announce()
            out["asked"] = await _ask(tenant_id, ini, items, lang=lang)
            out["held"] = bool(out["asked"])
        log.info("start_check_gate", tenant_id=tenant_id, initiative_id=iid, stage=stage,
                 capability=(cap or {}).get("term"), rules=len(rules), conflicts=len(found),
                 asked=out["asked"])
    except Exception as e:
        log.warning("start_check_gate_failed", initiative_id=iid, error=str(e)[:300])
    return out


def held_text(lang: str) -> str:
    return _t("Before the project sheet, a decision is needed — it's on the card.",
              "قبل ورقة المشروع في قرار لازم ناخده — هو عالكرت.", lang)


def approval_problems(tenant_id: str, iid: str, plan: dict) -> list:
    """approve_plan's check: an open start card, or a plan against the binding
    start decisions. Never raises ([] when unknown)."""
    try:
        if open_for(tenant_id, iid):
            return ["a start decision is still open"]
        return plan_problems(plan, binding(tenant_id, iid), _repos_ctx(tenant_id))
    except Exception as e:
        log.warning("start_check_approval_failed", initiative_id=iid, error=str(e)[:200])
        return []


def spec_problems(tenant_id: str, iid: str, specs: list) -> list:
    """The check-in split (gates.detail_milestone): same binding as the plan."""
    try:
        bind = binding(tenant_id, iid)
        repos = _repos_ctx(tenant_id)
        return capability_problems(specs, bind.get("capability"), repos) + \
            rule_problems(specs, bind, repos)
    except Exception as e:
        log.warning("start_check_spec_failed", initiative_id=iid, error=str(e)[:200])
        return []


def prompt_block(tenant_id: str, iid: str) -> str:
    """For the plan / check-in prompts: the binding start decisions."""
    try:
        lines = binding_lines(binding(tenant_id, iid))
    except Exception as e:
        log.debug("start_check_prompt_failed", error=str(e)[:160])
        return ""
    if not lines:
        return ""
    return ("START DECISIONS (made by the decision-maker on the start cards — binding for the "
            "UI, the features and the data; the plan is rejected if it breaks them):\n- "
            + "\n- ".join(lines))


# ── answers → the sheet / plan continue ──────────────────────────────────

def on_answer(tenant_id: str, question: dict, answer: str) -> dict:
    """architecture.on_answer for a start card (after reuse.on_answer set the
    ♻️ choice). Records the resolution. Never raises."""
    try:
        from initiatives import architecture, store  # noqa: PLC0415
        snap = store._load(question.get("raci_snapshot")) or {}
        st = (snap.get("arch") or {}).get("start") or {}
        if st.get("kind") == "rule":
            ok = architecture.accepted(answer)
            store.update_snapshot(tenant_id, int(question["id"]),
                                  {"arch_accepted": ok,
                                   "start_resolution": "follow" if ok else "exception"})
            return {"start": "rule", "resolution": "follow" if ok else "exception"}
        return {"start": st.get("kind") or ""}
    except Exception as e:
        log.warning("start_check_answer_failed", error=str(e)[:200])
        return {}


async def follow_up(tenant_id: str, iid: str, user_id: str) -> None:
    """After a start card was answered: the next card is on screen (queue), or —
    the last one — the kickoff redrafts the sheet with the decisions, or the plan
    is redrafted. Never raises."""
    try:
        from initiatives import question_queue, store  # noqa: PLC0415
        if open_for(tenant_id, iid) or question_queue.open_rows(tenant_id, iid):
            return
        ini = store.get(tenant_id, iid) or {}
        status = ini.get("status") or ""
        if status in ("kickoff", "draft", ""):
            await resume_kickoff(tenant_id, iid, user_id)
            return
        if status == "planning":
            from initiatives import gates, plan_store  # noqa: PLC0415
            from initiatives.architecture import project_lang  # noqa: PLC0415
            still = plan_store.pending(tenant_id, iid, ("plan_approval",))
            if still:
                await gates.withdraw_plan(tenant_id, iid, int(still["id"]),
                                          reason="start check answered", lang=project_lang(ini))
            rows = start_rows(tenant_id, iid, "active")
            note = "Binding start decisions: " + "; ".join(binding_lines(binding_from(rows)))
            gates.schedule_plan(tenant_id, iid, requested_by=user_id, note=note[:2000],
                                key=f"start:{max([int(r['id']) for r in rows] or [0])}")
    except Exception as e:
        log.warning("start_check_follow_up_failed", initiative_id=iid, error=str(e)[:300])


async def resume_kickoff(tenant_id: str, iid: str, user_id: str) -> bool:
    """The last start card of a kickoff is answered: the decisions are written
    into the conversation (binding lines → the sheet's decisions) and the sheet
    is drafted again — where the kickoff chat was. Never raises."""
    try:
        from initiatives import kickoff, store  # noqa: PLC0415
        from initiatives import kickoff_state as ks  # noqa: PLC0415
        ini = store.get(tenant_id, iid) or {}
        state = ((ini.get("charter_json") or {}).get("kickoff") or {})
        if not state or state.get("stage") in ("approved", "cancelled"):
            return False
        lang = state.get("lang") or "en"
        where = dict(state.get("start_where") or {})
        uid = state.get("start_uid") or user_id
        lines = binding_lines(binding(tenant_id, iid), lang)
        dec = state.setdefault("decisions", [])
        for ln in lines:
            if ln not in dec:
                dec.append(ln)
        import shared  # noqa: PLC0415

        async def say(msg: str) -> None:
            ks.add_turn(state, "squad", msg)
            store.save_kickoff(tenant_id, iid, state)
            if where.get("phone") or where.get("chat_id"):
                await shared.wa_send(where.get("phone") or "", msg, where.get("channel") or "",
                                     where.get("chat_id") or "")
        say.where = where or None
        text = _t("Decisions made on the cards (binding — rewrite the sheet to follow them):\n",
                  "قرارات انحسمت عالكروت (ملزمة — اكتب الورقة بناءً عليها):\n", lang) + \
            "\n".join(f"- {x}" for x in lines)
        await kickoff.ground(state, ini, [text], uid)
        out = await kickoff.llm_turn(state, text)
        lead = ""
        if ks.valid_synthesis(out):
            turn = ks.merge_synthesis(state, out)
            lead = kickoff.compose_turn(lang, noted=turn["noted"])
        state["stage"] = "discuss"
        await kickoff._draft_and_propose(state, ini, uid, say, [lead])
        log.info("start_check_kickoff_resumed", tenant_id=tenant_id, initiative_id=iid,
                 lines=len(lines), where=bool(where))
        return True
    except Exception as e:
        log.warning("start_check_resume_failed", initiative_id=iid, error=str(e)[:300])
        return False
