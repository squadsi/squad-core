"""initiatives/entities.py — EXISTING ENTITIES from the inventory, before anything is built.

Owner run 2026-10-27 (Acme Funnels, "why did the step create a funnels
migration although funnels exist?"): the inventory had CONFIRMED 172 funnel
files in Backend V1 — the ACA_DEF_Funnels model, the AddFunnelsEngine
migration (+ more), FunnelsController / PublicFunnelController /
AIFunnelController, Features/FunnelsFeatures — but the planner only saw
"<repo>: N files, e.g. <10 alphabetical paths>", wrote "existing funnels not
verified" as a silent plan assumption, and a step created a NEW Funnels
table + DbContext migration in FunnelsBack. Nobody asked reuse vs rebuild.

From now on (PURE here except the DB reads at the bottom):

  extract(rows)            code-map rows (initiative_code_links) → entities
                           {repo, kind, name, words, file, health, confidence, status};
                           kind ∈ table · model · migration · dbcontext · endpoint ·
                           service · dto (inventory role + path)
  nouns(text)              the nouns of a text (singular, lower-case; a few Arabic
                           domain words mapped)
  block(...)               the EXISTING ENTITIES prompt block per repo (ranked by
                           confidence + name match + health) with the inventory
                           run summary — replaces "10 alphabetical paths"
  creates_storage(text)    does a step CREATE a table / migration / DbContext / model?
  overlaps(plan, ents)     steps that would create an entity which already exists
                           (confirmed, working) in ANOTHER repo → the ♻️ / ➕ / 🆕
                           card (initiatives/reuse.py) — never a silent assumption
  contradicted(...)        assumptions that doubt / deny confirmed entities (rule
                           check) → rejected from the plan, asked instead
  decision_violations(...) a plan that still creates what the owner chose to reuse,
                           or changes a repo an active decision keeps read-only
  ensure_reconciliation()  a module kept separate → a data reconciliation goal
  brief_block(...)         a step brief's EXISTING ENTITIES + the reuse rule
  migration_check(...)     a step about to create storage that overlaps an existing
                           table without an authorising decision → held + asked
"""
from __future__ import annotations

import re
from collections import Counter
from typing import Iterable, Optional

from observability.logging import get_logger

log = get_logger(__name__)

STORAGE_KINDS = ("table", "model", "migration", "dbcontext")
KIND_ORDER = {"table": 0, "model": 1, "dbcontext": 2, "migration": 3, "endpoint": 4,
              "service": 5, "dto": 6}
KIND_LABEL = {"table": "tables", "model": "models", "dbcontext": "db contexts",
              "migration": "migrations", "endpoint": "endpoints", "service": "services",
              "dto": "dtos"}
KIND_ONE = {"table": "table", "model": "model", "dbcontext": "db context",
            "migration": "migration", "endpoint": "endpoint", "service": "service",
            "dto": "dto"}
HEALTH_W = {"working": 1.0, "partial": 0.7, "uncertain": 0.5, "dead": 0.1}
LIVE_HEALTH = ("working", "partial")
REUSE_PREFIX = "reuse_"
CHOICES = ("reuse", "extend", "new")

# words that name the KIND of a thing (or are noise), never what it is about
GENERIC = frozenset((
    "controller", "service", "model", "dto", "data", "interface", "job", "input", "output",
    "request", "response", "entity", "entitie", "table", "migration", "add", "create",
    "update", "seed", "seeder", "seeding", "impl", "base", "helper", "util", "config",
    "context", "dbcontext", "repository", "manager", "handler", "aca", "def", "fun", "api",
    "app", "src", "shared", "test", "spec", "new", "get", "set", "list", "item", "type",
    "index", "main", "core", "module", "feature", "public", "private", "the", "and", "for",
    "with", "from", "into", "that", "this", "use", "using", "via", "per", "all", "each",
    "its", "their", "file", "page", "component", "view", "dal", "domain", "infrastructure",
    "application", "web", "server", "client", "store", "engine", "generator", "builder",
    "factory", "provider", "option", "setting", "readme", "doc", "project", "backend",
    "frontend", "front", "back", "repo", "existing", "own", "build", "built", "step", "show",
    "display", "make", "check", "should", "must", "will", "can", "not", "also", "only",
    "when", "then", "than", "endpoint", "schema", "database", "ef", "sql", "net", "asp",
    "http", "rest", "crud", "dbset", "async", "task", "net", "one", "two", "via", "its",
    "keep", "own", "same", "other", "every", "first", "next", "later", "here", "there",
    "they", "them", "who", "what", "how", "why", "where", "which", "while", "after",
    "before", "about", "over", "under", "into", "onto", "without", "within", "between",
    "verified", "verify", "exist", "exists", "assume", "assumption", "unknown", "work",
    "working", "able", "need", "needs", "nothing", "anything", "something", "goal",
    "user", "owner", "customer", "id", "ids", "csv", "json", "yaml", "true", "false"))
_AR_NOUNS = {
    "قمع": "funnel", "قمعات": "funnel", "القمع": "funnel", "القمعات": "funnel",
    "بالقمع": "funnel", "للقمع": "funnel", "فانل": "funnel", "فانلز": "funnel",
    "الفانل": "funnel", "الفانلز": "funnel", "فنل": "funnel", "الفنل": "funnel",
    "قالب": "template", "قوالب": "template", "القالب": "template", "القوالب": "template",
    "دورة": "course", "دورات": "course", "الدورة": "course", "الدورات": "course",
    "طالب": "student", "طلاب": "student", "الطالب": "student", "الطلاب": "student",
    "دفع": "payment", "الدفع": "payment", "الدفعات": "payment",
}
_CREATE_RX = re.compile(
    r"(\b(create[sd]?|creating|add(s|ed|ing)?|new|introduc\w*|defin\w*|scaffold\w*|"
    r"generat\w*)\b|إنشاء|انشاء|أنشئ|انشئ|ننشئ|إضافة|اضافة|ضيف|نضيف|جديد|جديدة)", re.I)
_STORE_RX = re.compile(
    r"(\b(tables?|migrations?|db ?contexts?|dbset|entit(y|ies)|schema|data ?models?)\b|"
    r"[A-Za-z]+DbContext|جدول|جداول|مايغريشن|ميغريشن|ترحيل|قاعدة بيانات|قاعدة البيانات)", re.I)
_REMOVE_RX = re.compile(
    r"(\b(remov\w*|delet\w*|drop\w*|revert\w*|replac\w*|retir\w*|get rid)\b|شيل|احذف|حذف|"
    r"إزالة|ازالة|استبدال|استبدل|نشيل|منشيل)", re.I)
_DOUBT_RX = re.compile(
    r"(not (been )?verified|unverified|unknown|unclear|not sure|uncertain|assum\w*|"
    r"may not exist|might not exist|does ?n[o']t exist|do ?n[o']t exist|no existing|"
    r"not exist|nothing exists|from scratch|لم يتم التحقق|ما تم التحقق|غير مؤكد|مش متأكد|"
    r"غير معروف|غير موجود|مش موجود|لا يوجد|ما في|من الصفر)", re.I)
_READ_ONLY_RX = re.compile(
    r"(read[- ]?only|readonly|للقراءة فقط|للقراءة بس|قراءة فقط|بدون تعديل|دون تعديل|"
    r"لا تعديل|ما منعدّل|ما منعدل|لا يتم تعديل)", re.I)


# ── words / nouns (PURE) ─────────────────────────────────────────────────

def singular(w: str) -> str:
    w = (w or "").lower()
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 4 and w.endswith(("sses", "xes", "ches", "shes")):
        return w[:-2]
    if len(w) > 3 and w.endswith("s") and not w.endswith(("ss", "us", "is")):
        return w[:-1]
    return w


def split_words(name: str) -> list:
    """'ACA_DEF_Funnels' → ['aca', 'def', 'funnels']; 'IFunnelRoutingService' →
    ['i', 'funnel', 'routing', 'service']. PURE."""
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name or "")
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", s)
    return [w.lower() for w in re.split(r"[^A-Za-z0-9]+", s) if w]


def _keep(w: str) -> bool:
    return len(w) >= 3 and not w.isdigit() and w not in GENERIC and singular(w) not in GENERIC


def words_of(name: str) -> set:
    """The meaningful (singular) words of a NAME — kind words dropped."""
    return {singular(w) for w in split_words(name) if _keep(w)}


def nouns(text: str) -> Counter:
    """The nouns of free text (English + a few mapped Arabic domain words),
    singular, with their counts. PURE."""
    out: Counter = Counter()
    for w in re.findall(r"[A-Za-z][A-Za-z0-9_]{2,}", text or ""):
        parts = split_words(w)
        if len(parts) > 1 and parts[-1] in ("id", "ids", "key", "fk"):
            continue        # 'academyId' REFERENCES an academy — it never creates one
        for p in parts:
            if _keep(p):
                out[singular(p)] += 1
    for w in re.findall(r"[\u0600-\u06ff]{2,}", text or ""):
        en = _AR_NOUNS.get(w)
        if en:
            out[en] += 1
    return out


# ── entities (PURE) ──────────────────────────────────────────────────────

def _stem(path: str) -> str:
    base = (path or "").replace("\\", "/").rsplit("/", 1)[-1]
    base = re.sub(r"\.(cs|py|ts|tsx|js|jsx|java|kt|go|rb|php|sql|vb|fs)$", "", base, flags=re.I)
    return re.sub(r"\.(service|model|entity|controller|dto|component)$", "", base, flags=re.I)


def _role(row: dict) -> str:
    ev = row.get("evidence_json")
    ev = ev if isinstance(ev, dict) else {}
    return str(row.get("role") or ev.get("role") or "").lower()


def kind_of(row: dict) -> str:
    """Entity kind of a code-map row ('' = a plain file, not an entity). PURE."""
    ik = str(row.get("item_kind") or "file").lower()
    low = str(row.get("file_path") or row.get("file") or "").replace("\\", "/").lower()
    role = _role(row)
    if ik in ("db_table", "table"):
        return "table"
    if ik in ("endpoint", "route"):
        return "endpoint"
    if "/migrations/" in "/" + low or role == "migration":
        return "" if low.endswith("snapshot.cs") else "migration"
    if "dbcontext" in low:
        return "dbcontext"
    if "controller" in low or low.endswith((".routes.ts", "/urls.py", "views.py")):
        return "endpoint"
    if re.search(r"/dtos?/|dto\.|dtos\.", low):
        return "dto"
    if role == "data_model" or re.search(r"(^|/)(models?|entities|entity|domain)/|\.model\.|"
                                         r"\.entity\.", low):
        return "model"
    if re.search(r"service|(^|/)jobs?/|job\.|composer|generator|seeder|resolver", low):
        return "service"
    return ""


def extract(rows: Iterable[dict], names: Optional[dict] = None) -> list:
    """Code-map rows → entities (rejected rows dropped). names = project_id →
    the repo's Squad name (rows carry the atlas folder name). PURE."""
    names = names or {}
    out, seen = [], set()
    for r in rows or []:
        if (r.get("status") or "") == "rejected":
            continue
        kind = kind_of(r)
        if not kind:
            continue
        path = str(r.get("file_path") or "")
        symbol = str(r.get("item_kind") or "file") != "file"
        name = str(r.get("item_name") or "") if symbol else _stem(path)
        if kind == "migration" and not symbol:
            name = re.sub(r"^\d{6,}_", "", name)
        name = name.strip()[:120]
        repo = names.get(r.get("project_id")) or r.get("repo_name") or r.get("project_id") or "?"
        key = (repo, kind, name.lower())
        if not name or key in seen:
            continue
        seen.add(key)
        try:
            conf = float(r.get("confidence") or 0)
        except (TypeError, ValueError):
            log.debug("project_entity_confidence_invalid", raw=str(r.get("confidence"))[:20])
            conf = 0.0
        out.append({"repo": repo, "project_id": r.get("project_id") or "", "kind": kind,
                    "name": name, "words": sorted(words_of(name)), "file": path,
                    "health": r.get("health_override") or r.get("health") or "uncertain",
                    "confidence": round(conf, 2), "status": r.get("status") or "proposed"})
    return out


def confirmed_live(e: dict) -> bool:
    """Real, working code: confirmed in the review (or a strong proposal), not dead."""
    return e.get("health") in LIVE_HEALTH and (
        e.get("status") == "confirmed" or float(e.get("confidence") or 0) >= 0.8)


def score(e: dict, want: Counter) -> float:
    match = sum(1 for w in e.get("words") or [] if want.get(w))
    return (float(e.get("confidence") or 0.3) * (1.0 + 1.5 * match)
            * HEALTH_W.get(e.get("health") or "uncertain", 0.5)
            * (1.15 if e.get("status") == "confirmed" else 1.0))


def rank(ents: list, want: Counter) -> list:
    return sorted(ents, key=lambda e: (-score(e, want), KIND_ORDER.get(e["kind"], 9),
                                       e["name"].lower()))


def matching(ents: list, want) -> list:
    return [e for e in ents if set(e.get("words") or []) & set(want)]


def _repo_summary(summary: Optional[dict]) -> dict:
    """app → {count, roles, health} from the inventory run's summary_json.components."""
    out: dict = {}
    for c in (summary or {}).get("components") or []:
        app = str(c.get("app") or "")
        if not app:
            continue
        cur = out.setdefault(app, {"count": 0, "roles": Counter(), "health": c.get("health")})
        cur["count"] += int(c.get("count") or 0)
        cur["roles"].update(c.get("roles") or {})
    return out


def _label(e: dict) -> str:
    q = "" if e.get("status") == "confirmed" else "?"
    return f"{e['name']} [{e['health']}{q}]"


def block(rows: list, names: Optional[dict] = None, *, want: Optional[Counter] = None,
          summary: Optional[dict] = None, per_repo: int = 14, max_repos: int = 8,
          read_only: Iterable[str] = ()) -> str:
    """The EXISTING ENTITIES block for plan / milestone prompts: per repo, the
    entities ranked by confidence + name match + health, grouped by kind. PURE."""
    names = names or {}
    want = want or Counter()
    live_rows = [r for r in rows or [] if r.get("status") != "rejected"]
    ents = extract(live_rows, names)
    by_repo: dict = {}
    for e in ents:
        by_repo.setdefault(e["repo"], []).append(e)
    files: Counter = Counter()
    raw_names: dict = {}
    for r in live_rows:
        label = names.get(r.get("project_id")) or r.get("repo_name") or "?"
        files[label] += 1
        raw_names[label] = r.get("repo_name") or label
    if not by_repo and not files:
        return "(no code linked yet)"
    comp = _repo_summary(summary)
    ro = {x.lower() for x in read_only}

    def repo_score(repo: str) -> float:
        return sum(score(e, want) for e in rank(by_repo.get(repo) or [], want)[:per_repo])
    lines = ["EXISTING ENTITIES (from the inventory — reviewed, real code; REUSE or EXTEND "
             "these before creating anything with the same name; never create a second "
             "table / migration / model for a thing listed here without a decision):"]
    for repo in sorted(set(by_repo) | set(files),
                       key=lambda r: (-repo_score(r), -files[r], r))[:max_repos]:
        es = rank(by_repo.get(repo) or [], want)
        hits = matching(es, want) if want else []
        pick = (hits + [e for e in es if e not in hits])[:per_repo]
        tag = " (read-only for this project)" if repo.lower() in ro else ""
        head = f"- {repo}{tag}: {files[repo]} linked files"
        c = comp.get(raw_names.get(repo) or repo) or comp.get(repo)
        if c and c.get("roles"):
            top = ", ".join(f"{k} {v}" for k, v in c["roles"].most_common(4))
            head += f" ({top}; overall {c.get('health') or 'unknown'})"
        lines.append(head)
        kinds: dict = {}
        for e in pick:
            kinds.setdefault(e["kind"], []).append(e)
        for k in sorted(kinds, key=lambda x: KIND_ORDER.get(x, 9)):
            total = sum(1 for e in es if e["kind"] == k)
            shown = kinds[k][:6]
            more = f" (+{total - len(shown)} more)" if total > len(shown) else ""
            lines.append(f"    {KIND_LABEL.get(k, k)}: " + ", ".join(_label(e) for e in shown)
                         + more)
        if not kinds:
            paths = sorted({r.get("file_path") or "" for r in live_rows
                            if (names.get(r.get("project_id")) or r.get("repo_name")) == repo}
                           - {""})
            lines.append("    files: " + ", ".join(paths[:5]))
    return "\n".join(lines)


# ── storage-creating steps and overlaps (PURE) ──────────────────────────

_STORE_WORDS = (r"(tables?|migrations?|db ?contexts?|dbset|entit(y|ies)|schema|data ?models?|"
                r"models?)")
_STORE_WORDS_AR = r"(جدول|جداول|الجدول|الجداول|مايغريشن|ميغريشن|ترحيل|قاعدة بيانات|قاعدة البيانات)"
# 2026-10-28 (Alex, goal 2): "do not create a new table, migration, or model",
# "a row in the existing X table", "no tables of its own" held three steps as
# storage-creating. A negated or an EXISTING storage mention is not creation.
_STORE_LIST = (r"\b" + _STORE_WORDS + r"\b(\s*(,|/|\bor\b|\band\b|\bnor\b)\s*(,\s*)?"
               r"(\b(or|and|nor)\s+)?(\b(a|an|new|any)\s+)*" + _STORE_WORDS + r"\b)*")
_NOT_CREATING_RX = re.compile(
    r"(\b(do not|don't|does not|doesn't|never|must not|should not|shall not|without|"
    r"no|not|nor|instead of)\b[^.;:\n]{0,80}?" + _STORE_LIST
    + r"|\b(existing|current|already[- ]existing|already there)\b[^.;:\n]{0,60}?"
    + _STORE_LIST
    + r"|(بدون|دون|لا|ما|ممنوع|مش)\s[^.؛:\n]{0,60}?" + _STORE_WORDS_AR
    + r"(\s*(،|,|/|أو|او|ولا|و)\s*" + _STORE_WORDS_AR + r")*"
    + r"|" + _STORE_WORDS_AR + r"\S*\s+(\S+\s+){0,3}?(الموجود|الموجودة|الحالي|الحالية)\S*)",
    re.I)


# 2026-11-03 (card #441, the 5th such hold for Alex on one project): "add a NEW reversible
# migration that adds nullable columns to the existing funnel payment step model … no new
# table" was held as "would create a new payment table". An ADDITIVE change (a column /
# field / enum value on an EXISTING table) is EXTEND by definition — never a parallel copy.
_ADDITIVE_RX = re.compile(
    r"(\badditive\b|\badd(s|ed|ing)?\s+(an?\s+|the\s+|new\s+|nullable\s+|optional\s+){0,3}"
    r"(\w+\s+){0,3}?(columns?|fields?|propert(y|ies)|enum\s+(values?|members?))\b|"
    r"\bnullable\s+columns?\b|\bnew\s+columns?\b|\balter\s+(table|column)\b|"
    r"\bextend(s|ed|ing)?\s+the\s+existing\b|عمود|أعمدة|اعمدة|حقل جديد|حقول جديدة)", re.I)
_NEW_TABLE_RX = re.compile(
    r"(\b(new|create[sd]?|creating|introduc\w*|separate|parallel|second)\s+(an?\s+)?"
    r"(\w+\s+){0,3}?(tables?|db ?contexts?|dbset|schema)\b|\bcreate\s+table\b|"
    r"جدول جديد|جداول جديدة)", re.I)


def additive_only(text: str) -> bool:
    """PURE. The step only ADDS columns / fields / enum values to existing storage
    (no new table / DbContext / schema; 'no new table' is not one)."""
    t = _NOT_CREATING_RX.sub(" ", text or "")
    return bool(_ADDITIVE_RX.search(text or "")) and not _NEW_TABLE_RX.search(t)


def _on(name: str) -> bool:
    import os  # noqa: PLC0415
    return (os.getenv(name, "on") or "on").strip().lower() not in ("0", "off", "false", "no")


def creates_storage(text: str) -> bool:
    """A step that CREATES a table / migration / DbContext / data model (a step
    that mostly removes or replaces one does not count; 'do not create a
    table' / 'the existing X table' are not creation)."""
    t = _NOT_CREATING_RX.sub(" ", text or "")
    if not (_CREATE_RX.search(t) and _STORE_RX.search(t)):
        return False
    return len(_REMOVE_RX.findall(t)) < len(_CREATE_RX.findall(t))


def repo_mentioned(text: str, name: str) -> bool:
    """'V1' / 'Backend V1' / 'Acme Backend V1' all name 'Acme Backend V1'."""
    low = f" {(text or '').lower()} "
    toks = [t for t in re.split(r"\s+", (name or "").lower().strip()) if t]
    if not toks:
        return False
    cands = {" ".join(toks)}
    if len(toks) >= 2:
        cands.add(" ".join(toks[-2:]))
    last = toks[-1]
    if re.search(r"\d", last) or (len(last) >= 5 and last not in GENERIC):
        cands.add(last)
    return any(re.search(r"(?<![\w])" + re.escape(c) + r"(?![\w])", low) for c in cands)


def read_only_repos(decision_texts: Iterable[str], repo_names: Iterable[str]) -> list:
    """Repos an ACTIVE decision keeps read-only (e.g. 'parent projects (V1, AI
    Project, Main App) stay read-only'). PURE."""
    out: list = []
    names = list(repo_names)
    for txt in decision_texts or ():
        # only the CLAUSE that says read-only ('… parents (V1, …) stay read-only ·
        # build in FunnelsBack …' keeps V1 read-only, never FunnelsBack)
        for clause in re.split(r"[.·؛;\n|«»—]|،(?![^()]*\))", txt or ""):
            if not _READ_ONLY_RX.search(clause):
                continue
            for n in names:
                if n not in out and repo_mentioned(clause, n):
                    out.append(n)
    return out


def strip_repo(text: str, repo: str) -> str:
    """The text without the step's own repo name ('FunnelsBack' is no evidence
    that a step there is about funnels). PURE."""
    t = text or ""
    for form in {repo or "", (repo or "").replace(" ", "")} - {""}:
        t = re.sub(r"(?<![A-Za-z])" + re.escape(form) + r"(?![a-z])", " ", t, flags=re.I)
    return t


def spec_text(sp: dict) -> str:
    return strip_repo(f"{sp.get('title') or ''}\n{sp.get('brief') or ''}\n" + " ".join(
        str(f) for f in (sp.get("files") or sp.get("file_scopes") or [])), sp.get("repo") or "")


def plan_specs(plan: dict) -> list:
    return [sp for f in (plan or {}).get("features") or [] for m in f.get("milestones") or []
            for sp in m.get("specs") or []]


def overlaps(plan: dict, ents: list, *, read_only: Iterable[str] = (),
             forced: Iterable[str] = (), decided: Iterable[str] = ()) -> list:
    """Steps that would CREATE an entity (table / migration / model / DbContext)
    whose noun already exists — confirmed, working — in ANOTHER repo. forced =
    nouns from contradicted() (asked even without such a step); decided = nouns
    the owner already answered. → [{noun, specs, repo_new, existing, repos,
    read_only}], one per noun (≤ 4). PURE."""
    live = [e for e in ents if confirmed_live(e)]
    ro = {x.lower() for x in read_only}
    done = {str(d).lower() for d in decided}
    by_noun: dict = {}

    def add(noun: str, spec_title: str, repo_new: str) -> None:
        if noun in done:
            return
        have = [e for e in live if noun in (e.get("words") or [])
                and (not repo_new or e["repo"].lower() != repo_new.lower())]
        if not any(e["kind"] in STORAGE_KINDS for e in have):
            return
        it = by_noun.setdefault(noun, {"noun": noun, "specs": [], "repo_new": repo_new,
                                       "existing": [], "repos": []})
        if spec_title and spec_title not in it["specs"]:
            it["specs"].append(spec_title)
        it["repo_new"] = it["repo_new"] or repo_new
        for e in rank(have, Counter({noun: 1})):
            if e not in it["existing"]:
                it["existing"].append(e)
            if e["repo"] not in it["repos"]:
                it["repos"].append(e["repo"])
    for sp in plan_specs(plan):
        txt = spec_text(sp)
        if creates_storage(txt):
            for n in nouns(txt):
                add(n, sp.get("title") or "", sp.get("repo") or "")
    for n in forced or ():
        add(singular(str(n)), "", "")
    out = []
    for it in by_noun.values():
        it["existing"] = sorted(it["existing"], key=lambda e: (KIND_ORDER.get(e["kind"], 9),
                                                               -score(e, Counter())))[:12]
        it["read_only"] = any(r.lower() in ro for r in it["repos"])
        out.append(it)
    out.sort(key=lambda i: (-len(i["specs"]), -len(i["existing"]), i["noun"]))
    return out[:4]


def contradicted(assumptions: list, ents: list) -> list:
    """Rule check: plan assumptions that doubt / deny what the inventory
    CONFIRMED ('existing funnels were not verified', 'no funnel table exists')
    → [{idx, text, nouns}]. PURE."""
    live_words: set = set()
    for e in ents:
        if confirmed_live(e) and e["kind"] in STORAGE_KINDS + ("endpoint",):
            live_words |= set(e.get("words") or [])
    out = []
    for i, a in enumerate(assumptions or []):
        txt = str((a or {}).get("text") if isinstance(a, dict) else a or "")
        if not _DOUBT_RX.search(txt):
            continue
        hit = sorted(set(nouns(txt)) & live_words)
        if hit:
            out.append({"idx": i, "text": txt[:400], "nouns": hit})
    return out


def choice_of(answer: str) -> str:
    """reuse | extend | new from the owner's answer ('' = unclear). PURE."""
    a = (answer or "").strip().lower()
    if re.search(r"(^|\b)extend\b|➕|نوسّع|نوسع|وسّع|وسع|نزيد عليه|نكمّل عليه", a):
        return "extend"
    if re.search(r"(^|\b)(reuse|use (what|the) exist\w*|use existing)\b|♻️|نستعمل|نستخدم|"
                 r"استعمل|استخدم|الموجود", a):
        return "reuse"
    if re.search(r"(^|\b)(new|build new|separate)\b|🆕|من جديد|جديد|منفصل", a):
        return "new"
    return ""


def choice_sentence(noun: str, choice: str, repos: list) -> str:
    """The binding line a plan / step brief follows. PURE."""
    where = ", ".join(repos[:3]) or "the existing system"
    if choice == "reuse":
        return (f"{noun}: REUSE what already exists in {where} (reach it through that "
                f"system's API) — never create a second table / migration / model for it")
    if choice == "extend":
        return (f"{noun}: EXTEND what already exists in {where} — add only what is missing "
                f"there; no parallel copy elsewhere")
    if choice == "new":
        return (f"{noun}: build it NEW in its own module (decision-maker's choice) and keep "
                f"its data reconciled with {where}")
    return f"{noun}: {choice}"


def reuse_decisions(answered: list) -> dict:
    """noun → {choice, text, repos} from the owner's answered reuse cards
    (architecture.answered() rows with cat reuse_<noun>). PURE."""
    out: dict = {}
    for a in answered or []:
        cat = str(a.get("cat") or "")
        if not cat.startswith(REUSE_PREFIX):
            continue
        noun = cat[len(REUSE_PREFIX):]
        out[noun] = {"choice": a.get("choice") or choice_of(a.get("answer") or ""),
                     "text": a.get("text") or "", "repos": a.get("repos") or []}
    return out


def decision_violations(plan: dict, reuse: dict, read_only: Iterable[str] = ()) -> list:
    """Plan errors (one repair round): a step that still CREATES storage for a
    noun the owner chose to reuse / extend; a step on a repo an active decision
    keeps read-only. PURE."""
    errs = []
    ro = {x.lower(): x for x in read_only}
    for sp in plan_specs(plan):
        txt = spec_text(sp)
        if creates_storage(txt):
            for n in nouns(txt):
                d = reuse.get(n) or {}
                if d.get("choice") in ("reuse", "extend"):
                    errs.append(f"'{sp.get('title')}' creates new storage for '{n}' but the "
                                f"decision-maker decided: {d.get('text') or d.get('choice')}")
                    break
        repo = (sp.get("repo") or "").lower()
        if repo and repo in ro:
            errs.append(f"'{sp.get('title')}' changes {ro[repo]}, which an active decision keeps "
                        "read-only — use its existing API, or the decision-maker changes that "
                        "decision first")
    return errs


_RECON_RX = re.compile(r"(reconcil\w*|sync\w*|مزامنة|مطابقة|توحيد|تسوية)", re.I)


def ensure_reconciliation(plan: dict, separate: dict, lang: str = "en") -> bool:
    """The owner kept a module SEPARATE from an existing one (choice 'new'): the
    plan gets a data reconciliation goal unless it already has one. separate =
    noun → [existing repos]. Mutates plan; True = added. PURE."""
    if not separate or not (plan or {}).get("features"):
        return False
    for f in plan["features"]:
        for m in f.get("milestones") or []:
            if _RECON_RX.search(f"{m.get('title')} {m.get('outcome')}"):
                return False
    ar = (lang or "en").startswith("ar")
    what = ", ".join(sorted(separate))
    where = ", ".join(sorted({r for v in separate.values() for r in v or []}))[:200] or "—"
    m = {"title": f"مطابقة البيانات مع {where}" if ar else f"Data reconciliation with {where}",
         "outcome": (f"بيانات {what} بالوحدة الجديدة متطابقة مع {where} — مصدر واحد وبلا تكرار"
                     if ar else f"{what} data in the new module matches {where} — one source "
                                "of truth, no duplicates"),
         "acceptance": ([f"نفس {what} بيظهر بنفس القيم بالمكانين",
                         "أي تعديل بمكان بيوصل للمكان التاني"] if ar else
                        [f"the same {what} shows the same values in both places",
                         "a change in one place reaches the other"]),
         "spec_estimate": 5, "specs": [], "detail_level": "outline"}
    plan["features"][-1].setdefault("milestones", []).append(m)
    return True


# ── step briefs (PURE) ───────────────────────────────────────────────────

def brief_block(ents: list, text: str, spec_repo: str, *, reuse: Optional[dict] = None,
                read_only: Iterable[str] = (), cap: int = 10) -> str:
    """The step's EXISTING ENTITIES (matched to its nouns) + the reuse rule. PURE."""
    want = nouns(text)
    hits = [e for e in rank(matching(ents, want), want)
            if confirmed_live(e) or e.get("status") == "confirmed"][:cap]
    rel = {n: d for n, d in (reuse or {}).items() if n in want}
    if not hits and not rel:
        return ""
    ro = {x.lower() for x in read_only}
    lines = ["EXISTING ENTITIES (from inventory) matching this step:"]
    by_repo: dict = {}
    for e in hits:
        by_repo.setdefault(e["repo"], []).append(e)
    for repo, es in by_repo.items():
        tag = " (read-only for this project)" if repo.lower() in ro else ""
        lines.append(f"- {repo}{tag}: " + ", ".join(
            f"{KIND_ONE.get(e['kind'], e['kind'])} {_label(e)}" for e in es))
    if rel:
        lines.append("Decided by the decision-maker (binding): "
                     + "; ".join(d.get("text") or f"{n}: {d.get('choice')}"
                                 for n, d in rel.items()))
    lines.append("REUSE RULE: begin your plan with ONE line 'Reuse: REUSE | EXTEND | NEW — why' "
                 "for the things above. REUSE / EXTEND = call or extend the listed code (from "
                 f"{spec_repo or 'this repo'}: through its existing API / client). NEW only "
                 "because of a decision that allows it (quote it); without one, do NOT create "
                 "a table, migration, DbContext or model for any of them — stop and say so.")
    return "\n".join(lines)


def migration_check(es: dict, ents: list, reuse: dict, *, answered: bool = False) -> dict:
    """PURE: a step about to CREATE storage whose nouns overlap existing tables /
    models / migrations in ANOTHER repo of the project without an authorising
    decision → {hold, nouns, existing, reason}. Authorising = the owner chose
    'new' for that noun, or answered this step's own pre-check."""
    txt = spec_text(es)
    if answered or not creates_storage(txt):
        return {}
    if additive_only(txt):
        return {}      # 2026-11-03: a column / enum on an existing table = EXTEND, not a copy
    repo = (es.get("repo") or "").lower()
    want = nouns(txt)
    over = [e for e in ents if e["kind"] in STORAGE_KINDS and confirmed_live(e)
            and e["repo"].lower() != repo and set(e.get("words") or []) & set(want)]
    if not over:
        return {}
    hit = sorted({w for e in over for w in e.get("words") or []} & set(want))
    blocked = [n for n in hit if (reuse.get(n) or {}).get("choice") != "new"]
    if not blocked:
        return {}
    against = [n for n in blocked if (reuse.get(n) or {}).get("choice") in ("reuse", "extend")]
    return {"hold": True, "nouns": blocked, "existing": rank(over, want)[:6],
            "repos": sorted({e["repo"] for e in over}),
            "reason": "contradicts_decision" if against else "no_decision"}


def precheck_texts(es: dict, chk: dict) -> tuple:
    """(en, ar) of a held step's card (≤ 6 lines, no ids). PURE."""
    ex = chk.get("existing") or []
    repos = ", ".join(sorted({e["repo"] for e in ex}))
    names = ", ".join(e["name"] for e in ex[:4])
    noun = ", ".join(chk.get("nouns") or [])
    title = es.get("title") or ""
    if chk.get("reason") == "contradicts_decision":
        en_why = "You decided to use what exists — this step would build a second copy."
        ar_why = "إنت قررت نستعمل الموجود — هالخطوة كانت رح تعمل نسخة تانية."
    else:
        en_why = "No decision of yours says to build a second copy."
        ar_why = "ما في قرار منك بيقول نعمل نسخة تانية."
    en = (f"⏸️ I held the step '{title}': it would create a new {noun} table / migration, but "
          f"{noun} already exists and works in {repos} ({names}).\n{en_why}\nWhat should this "
          "step do?")
    ar = (f"⏸️ وقّفت خطوة «{title}»: كانت رح تعمل جدول / migration جديد لـ {noun}، بس {noun} "
          f"موجود وشغّال بـ {repos} ({names}).\n{ar_why}\nشو لازم تعمل هالخطوة؟")
    return en, ar


# ── DB reads (never raise) ───────────────────────────────────────────────

def _db():
    import db  # noqa: PLC0415 — late import: tests monkeypatch db
    return db


def repo_names(tenant_id: str) -> dict:
    try:
        from initiatives import store  # noqa: PLC0415
        return {r["project_id"]: r["name"] for r in store.tenant_repos(tenant_id)}
    except Exception as e:
        log.debug("project_entities_repos_failed", error=str(e)[:160])
        return {}


def load(tenant_id: str, iid: str, rows: Optional[list] = None,
         names: Optional[dict] = None) -> list:
    try:
        if rows is None:
            from initiatives import code_map  # noqa: PLC0415
            rows = code_map.code_list(tenant_id, iid)
        return extract(rows, names if names is not None else repo_names(tenant_id))
    except Exception as e:
        log.warning("project_entities_load_failed", initiative_id=iid, error=str(e)[:200])
        return []


def inventory_summary(tenant_id: str, iid: str) -> dict:
    try:
        from initiatives import inventory_store  # noqa: PLC0415
        s = (inventory_store.get_run(tenant_id, iid) or {}).get("summary_json") or {}
        return s if isinstance(s, dict) else {}
    except Exception as e:
        log.debug("project_entities_summary_failed", initiative_id=iid, error=str(e)[:160])
        return {}


def active_decision_texts(tenant_id: str, iid: str) -> list:
    """Active charter items + architecture answers (the texts that may keep a
    repo read-only). A changed rule (initiatives/decision_change.py) supersedes
    the old row — only ACTIVE texts count."""
    try:
        rows = _db().fetch_all(
            "SELECT title, outcome, subject_kind, subject_key, raci_snapshot FROM decision_log "
            "WHERE tenant_id = %s AND initiative_id = %s AND status = 'active' AND "
            "(decision_type = 'charter_item' OR subject_kind = 'architecture')",
            (tenant_id, iid)) or []
        from initiatives import architecture, store  # noqa: PLC0415
    except Exception as e:
        log.debug("project_entities_decisions_failed", initiative_id=iid, error=str(e)[:160])
        return []
    out = []
    for r in rows:
        if r.get("subject_kind") == "architecture":
            snap = r.get("raci_snapshot")
            snap = snap if isinstance(snap, dict) else (store._load(snap) or {})
            # the binding line ('ok' = the proposal on the card, e.g. a kept rule)
            out.append(architecture.decision_text({**r, "raci_snapshot": snap})[2])
        else:
            out.append(str(r.get("title") or ""))
    return [x for x in out if x]


def read_only_for(tenant_id: str, iid: str) -> list:
    names = list(repo_names(tenant_id).values())
    return read_only_repos(active_decision_texts(tenant_id, iid), names) if names else []


def step_reuse_decisions(rows: list) -> dict:
    """noun → {choice, text, repos, from_step} from the owner's answers to held-step
    cards («⏸️ I held the step …» → ➕ extend), oldest first so the latest wins. PURE."""
    out: dict = {}
    for r in rows or []:
        snap = r.get("raci_snapshot") or {}
        ru = snap.get("reuse") if isinstance(snap, dict) else None
        if not isinstance(ru, dict) or not ru.get("noun"):
            continue
        ans = str(r.get("outcome") or "")
        ans = ans.split(":", 1)[1].strip() if ans.lower().startswith("answer:") else ans
        choice = ru.get("choice") or choice_of(ans)
        if choice not in CHOICES:
            continue
        out[ru["noun"]] = {"choice": choice, "repos": ru.get("repos") or [],
                           "text": choice_sentence(ru["noun"], choice, ru.get("repos") or [])
                           + f" (the decision-maker's answer on a held step, decision "
                             f"#{r.get('id')})",
                           "from_step": int(r.get("id") or 0)}
    return out


def _step_answers(tenant_id: str, iid: str) -> list:
    try:
        return _db().fetch_all(
            "SELECT id, outcome, raci_snapshot FROM decision_log WHERE tenant_id = %s AND "
            "initiative_id = %s AND subject_kind = 'epic_spec' AND status = 'active' AND "
            "decided_by IS NOT NULL AND raci_snapshot ? 'reuse' ORDER BY decided_at, id",
            (tenant_id, iid)) or []
    except Exception as e:
        log.debug("project_entities_step_answers_failed", error=str(e)[:160])
        return []


def reuse_for(tenant_id: str, iid: str) -> dict:
    """The owner's reuse decisions: the architecture (plan) answers, plus — 2026-11-03,
    Alex answered ➕ extend for 'payment' five times on one project — his answers on
    held steps for nouns the plan never decided (remembered: not asked again)."""
    try:
        from initiatives import architecture  # noqa: PLC0415
        out = reuse_decisions(architecture.answered(tenant_id, iid))
        from initiatives import store  # noqa: PLC0415
        rows = [{**r, "raci_snapshot": r.get("raci_snapshot") if isinstance(
            r.get("raci_snapshot"), dict) else (store._load(r.get("raci_snapshot")) or {})}
            for r in _step_answers(tenant_id, iid)]
        for noun, d in step_reuse_decisions(rows).items():
            out.setdefault(noun, d)
        return out
    except Exception as e:
        log.debug("project_entities_reuse_failed", error=str(e)[:160])
        return {}


def spec_precheck_answered(tenant_id: str, es_id: int) -> bool:
    """The owner already answered this step's migration pre-check."""
    try:
        return bool(_db().fetch_one(
            "SELECT 1 AS x FROM decision_log WHERE tenant_id = %s AND subject_kind = 'epic_spec' "
            "AND subject_key = %s AND status = 'active' AND raci_snapshot ? 'reuse' LIMIT 1",
            (tenant_id, str(int(es_id)))))
    except Exception as e:
        log.debug("project_entities_spec_answer_failed", error=str(e)[:160])
        return False

