"""initiatives/step_bounds.py — Phase 5 "step boundaries" (2026-10-29, Acme Funnels).

What went wrong (ACME-FUNNELS-FORENSICS §2.3–2.4, §2.8, §5.4): endpoints were
delivered by the next "tests" step (66→67, 73→74); front step 77 opened a FunnelsBack
PR (#24) that re-created the SKIPPED back step 72 under another route; duplicate PRs
(funnelsback #10/#18/#19, funnelsfront#1) were left open; the "delete the DB" step left
everything on disk; three V1 clients coexist; ~890 dead lines.

16. Each step works only in its own repo(s) and on its own kind of deliverable:
    * bounds_for() — the step's allowed repo(s) + deliverable kinds (endpoint / client /
      ui / test / migration / delete) + its planned routes, recorded at split time
      (epic_events "step_bounds", plan_store._spec_rows) and injected in the brief;
    * PR open (gate_guard.pr_hold): a PR in a repo the step is not assigned to is NOT
      opened (held, recorded) → the step is not done + ONE owner card;
    * step completion (the tick, after the Phase-3 constraints): the PR's diff is read —
      a 'tests' step adding routes, a step adding another step's planned endpoint, an
      endpoint step whose PR has no endpoint → NOT done + ONE card «هالخطوة عملت شغل خطوة
      تانية»; the other step is told too (event "bounds_elsewhere" + the same card).
17. A skipped / failed step stops its dependants: dependants() = explicit deps
    (transitive) + contract consumers (briefs that call its routes) + same capability;
    they are held and the owner gets ONE card: 🔁 retry the step / ✏️ re-plan the goal /
    ⏭️ skip them too. Until then the skipped step does NOT satisfy a dependency and its
    deliverable built by any other step is a bounds violation.
18. No zombie PRs / dead code:
    (a) janitor(): a retried / superseded step's older OPEN PRs (Squad-authored, branch
        squadcode/*, only ours) are closed with a comment linking the replacement;
    (b) goal_hygiene(): at goal end — open Squad PRs not linked to a live step, duplicate
        client classes for the same external system, new files/classes nobody
        references (+ [Obsolete] / compile-removed) → on the goal card; above the
        threshold the goal is not 'done';
    (c) delete_verified(): a delete/remove step is done only when its targets are gone
        (marked obsolete / excluded from the build is NOT gone).

Flags (env, registry): projects-step-bounds (on), projects-pr-janitor
(on | report | off), goal-hygiene-max-dead-lines (150). Never raises from the hooks.
"""
from __future__ import annotations

import re
from typing import Iterable, Optional

from initiatives import bounds_modify as bm  # 2026-11-03 step 119: an endpoint CHANGE counts
from initiatives import dead_conventions as dc  # pure helpers (2026-11-02)
from initiatives.dead_conventions import DEAD_MARK, hygiene_lines  # noqa: F401 — re-export
from initiatives.step_bounds_cards import (  # noqa: F401 — re-export (2026-11-02 split)
    _pr_ref,
    bounds_card,
    cleared_card,
    dependants_card,
)
from initiatives.step_bounds_extend import endpoint_changes, extends_existing  # noqa: F401
from observability.logging import get_logger

log = get_logger(__name__)

EV_BOUNDS = "step_bounds"
EV_PR_HELD = "bounds_pr_held"
EV_HELD_ASKED = "bounds_held_asked"
EV_CHECKED = "bounds_checked"
EV_EXCEPTION = "bounds_exception"
EV_ELSEWHERE = "bounds_elsewhere"
EV_HELD = "dependants_held"
EV_RELEASED = "dependants_released"
EV_SUPERSEDED = "step_superseded"
EV_CLOSED = "zombie_pr_closed"
EV_REPLAN = "replan_requested"
EV_JANITOR = "pr_janitor_ran"
EV_DEAD_KEPT = "dead_code_kept"     # «📌 مش ميت، خلّيه» on the goal card: excluded for the project
SNAP_KEY = "bounds_hold"
DEP_KEY = "dependants_hold"
BOT_HINT = "squadcode"
BRANCH_PREFIX = __import__("branding").own_branch_prefixes()   # tuple: current + legacy prefix
LIVE = ("planned", "dispatched", "executing", "pr_open", "blocked", "partial_success")


def enabled() -> bool:
    return True


def janitor_mode() -> str:
    return "on"


def max_dead_lines() -> int:
    return 150


# ── PURE: what a step is allowed to deliver ──────────────────────────────

_TEST_TITLE_RX = re.compile(r"\b(tests|testing|e2e)\b|\btest\b(?![-\w])|اختبار|اختبارات", re.I)
_WITH_TESTS_RX = re.compile(r"\b(with|and|plus)\s+(\w+\s+)?tests?\b|\+\s*tests?\b|مع (ال)?اختبار",
                            re.I)
_METHOD_RX = r"(GET|POST|PUT|PATCH|DELETE)"
_ENDPOINT_TITLE_RX = re.compile(
    r"\b(endpoints?|routes?|controller|proxy)\b|(^|[\s:])" + _METHOD_RX + r"\b|نقطة|اندبوينت|"
    r"إندبوينت")
_ENDPOINT_BRIEF_RX = re.compile(
    r"^\s*(expose|add an? (\w+[ -]){0,3}(endpoint|route)|add an? " + _METHOD_RX + r"\b|"
    r"create an? (\w+ ){0,2}(endpoint|route)|implement an? (\w+ ){0,2}(endpoint|route))", re.I)
_CLIENT_RX = re.compile(r"\b(client|sdk|wrapper)\b|عميل", re.I)
_MIGRATION_RX = re.compile(r"\b(migrations?|db ?context|ef core|database|tables?|schema)\b|"
                           r"قاعدة (ال)?بيانات|جدول|مايغريشن", re.I)
_DELETE_RX = re.compile(r"^\s*(delete|remove|drop|retire|clean ?up|get rid of)\b|^\s*(حذف|احذف|"
                        r"إزالة|ازالة|شيل)", re.I)
_UI_TITLE_RX = re.compile(r"\b(page|dialog|button|component|screen|ui|form|modal)\b|صفحة|زر|"
                          r"واجهة|نافذة", re.I)
_ROUTE_IN_TEXT_RX = re.compile(r"\b" + _METHOD_RX + r"\s+(/[\w{}\-/.:]+)")
_PATH_IN_TEXT_RX = re.compile(r"(?<![\w.])(/[a-z][\w\-]*(?:/[\w{}\-.:]+)+)")


def _first_sentence(text: str) -> str:
    return re.split(r"(?<=[.!?؟])\s|\n", (text or "").strip(), maxsplit=1)[0]


def _is_ui_repo(repo: str) -> bool:
    try:
        from initiatives import design_inherit as di  # noqa: PLC0415
        return di.is_ui_spec(repo or "", "", "")
    except Exception as e:  # noqa: BLE001
        log.debug("step_bounds_ui_repo_failed", error=str(e)[:120])
        return bool(re.search(r"front|web|ui", repo or "", re.I))


def kinds_of(title: str, brief: str, repo: str) -> list:
    """PURE. The deliverable kinds a step is FOR. A 'tests' step is tests only."""
    title, brief = title or "", brief or ""
    if _TEST_TITLE_RX.search(title) and not _WITH_TESTS_RX.search(title):
        return ["test"]
    out = []
    first = _first_sentence(brief)
    ui_repo = _is_ui_repo(repo)
    if _DELETE_RX.search(title) or _DELETE_RX.search(first):
        out.append("delete")
    client_title = bool(_CLIENT_RX.search(title)) and not re.search(r"\bendpoints?\b", title, re.I)
    planned = any(m for m, _p in routes_of(f"{title}\n{first}"))
    if not ui_repo and not client_title and (_ENDPOINT_TITLE_RX.search(title) or planned
                                             or _ENDPOINT_BRIEF_RX.search(first)):
        out.append("endpoint")
    if _CLIENT_RX.search(title) or re.search(r"^\s*(add|create|build) an? (\w+ ){0,3}client\b",
                                             first, re.I):
        out.append("client")
    if ui_repo or (_UI_TITLE_RX.search(title) and not out):
        out.append("ui")
    if _MIGRATION_RX.search(title) and "delete" not in out:
        out.append("migration")
    # nothing recognisable → 'any' (no kind restriction — only the repo + other steps'
    # planned deliverables are checked); tests next to the work: only when asked (test_guard)
    return (out or ["any"]) + ["test"]


def _norm_path(p: str) -> str:
    p = re.sub(r"\{[^}]*\}|:\w+", "{}", (p or "").strip().rstrip(".,;)").lower())
    p = re.sub(r"^/?(api/)?(v\d+/)?", "/", p)
    return p.rstrip("/") or "/"


def routes_of(text: str) -> list:
    """PURE. [(method|'', normalised path)] planned in a title/brief."""
    out, seen = [], set()
    for m in _ROUTE_IN_TEXT_RX.finditer(text or ""):
        k = (m.group(1).upper(), _norm_path(m.group(2)))
        if k not in seen:
            seen.add(k)
            out.append(k)
    for m in _PATH_IN_TEXT_RX.finditer(text or ""):
        p = _norm_path(m.group(1))
        if "." in p.rsplit("/", 1)[-1] or any(k[1] == p for k in out):
            continue        # a file path, or already planned with its method
        out.append(("", p))
    return out


def _camel(s: str) -> list:
    return [w for w in re.split(r"[^A-Za-z0-9]+|(?<=[a-z0-9])(?=[A-Z])", s or "") if w]


def stem(w: str) -> str:
    w = (w or "").lower()
    for suf in ("ing", "ed", "es", "e", "s", "d"):
        if w.endswith(suf) and len(w) - len(suf) >= 3:
            return w[: -len(suf)]
    return w


def tokens(text: str) -> set:
    return {stem(w) for w in _camel(text or "") if len(w) >= 3}


def bounds_for(es: dict) -> dict:
    """PURE. {repos, kinds, routes, extends} recorded at split time."""
    seen: list = []
    for r in [es.get("repo")] + list(es.get("repos") or []):
        if r and r.lower() not in [x.lower() for x in seen]:
            seen.append(r)
    text = f"{es.get('title') or ''}\n{_first_sentence(es.get('brief') or '')}"
    from initiatives import env_run  # noqa: PLC0415 — B2: kind human_run (owner runs it)
    return {"repos": seen, "kinds": kinds_of(es.get("title") or "", es.get("brief") or "",
                                             es.get("repo") or "")
            + ([env_run.KIND] if env_run.is_human_run(es) else []),
            "routes": [list(r) for r in routes_of(text)], "extends": extends_existing(es)}


def brief_block(b: dict) -> str:
    """The STEP BOUNDS block of a brief (checked on the PR)."""
    if not b or not b.get("repos"):
        return ""
    kinds = [k for k in b.get("kinds") or [] if k != "test"] or ["test"]
    kinds = [k for k in kinds if k != "any"]
    words = {"endpoint": "the endpoint(s) named above", "client": "client code",
             "ui": "the UI named above", "test": "tests only (no endpoints, routes, "
             "controllers, UI or migrations)", "migration": "the storage change named above",
             "delete": "removing the named files/tables (they must be GONE — not marked obsolete "
             "or excluded from the build)", "human_run": "the artifacts for a run the team does "
             "(scripts, rollback, runbook) — not the run itself"}
    lines = ["STEP BOUNDS (checked on the PR — a breach means the step is NOT done):",
             f"- Work ONLY in: {', '.join(b['repos'])}. A change in any other repo is not "
             "opened as a PR; it belongs to another step.",
             *([f"- This step delivers: {'; '.join(words.get(k, k) for k in kinds)}."]
               if kinds else [])]
    if b.get("routes"):
        lines.append("- Planned route(s): " + ", ".join(
            f"{m} {p}".strip() for m, p in b["routes"][:5]))
    lines.append("- Do not build what another step of the goal is for (endpoints, routes, UI, "
                 "tools / checks), even if it is missing — stop and say which step is missing instead.")
    from initiatives import migration_guard  # noqa: PLC0415 — B1
    lines += [x for x in [migration_guard.brief_rule()] if x]
    return "\n".join(lines)


# ── PURE: what a diff delivers ───────────────────────────────────────────

_EP_RXS = (
    re.compile(r"\.Map(Get|Post|Put|Patch|Delete)\(\s*@?\"([^\"]*)\""),
    re.compile(r"\[Http(Get|Post|Put|Patch|Delete)(?:\(\s*\"([^\"]*)\"\s*\))?\]"),
    re.compile(r"\b(?:router|app|server|api)\.(get|post|put|patch|delete)\(\s*['\"`]([^'\"`]+)"),
    re.compile(r"@(?:app|router|api)\.(get|post|put|patch|delete)\(\s*['\"]([^'\"]+)"),
    re.compile(r"@(Get|Post|Put|Patch|Delete)(?:Mapping)?\(\s*['\"]?([^'\")]*)"),
)
_UI_FILE_RX = re.compile(r"\.(html|scss|css|tsx|jsx|vue|svelte)$|\.component\.ts$", re.I)
_MIG_FILE_RX = re.compile(r"(/migrations?/|\.sql$|schema\.prisma$)", re.I)
_SRC_EXT = (".cs", ".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".go", ".java", ".kt", ".rb",
            ".php", ".vue", ".svelte")
_GENERIC = {stem(w) for w in ("endpoint", "endpoints", "api", "v1", "v2", "map", "route", "routes",
                              "controller", "handler", "service", "src", "app", "the", "and",
                              "for", "with", "via", "new", "existing", "http", "async")}


_BACKEND_FILE_RX = re.compile(
    r"(/migrations?/|\.sql$|schema\.prisma$|dbcontext|\.(cs|py|go|java|kt|rb|php|csproj)$|"
    r"(^|/)(server|backend|controllers?|repositories|prisma)/)", re.I)
_BACKEND_WORD_RX = re.compile(r"\b(migrations?|tables?|dbcontext|db context|entity framework|ef core|"
                              r"controllers?|endpoints?|repository|schema)\b|جدول|مايغريشن", re.I)
_FRONT_EXT_RX = re.compile(r"\.(ts|js|mjs|json|svg|png|md|less)$", re.I)


def ui_only(es: dict, b: Optional[dict] = None) -> bool:
    """PURE (2026-11-02, card #413). A step whose deliverable is UI only — no planned
    file / scope names a backend or migration path or word, every real file path is a
    front-end / test file, and its kinds are ui (+ test / client). Such a step never
    creates a table or a migration, so the "would create a new <noun> table" pre-check
    skips it. Scopes are often prose ("Funnel builder publish component in Main App")."""
    scopes = [str((f.get("path") if isinstance(f, dict) else f) or "").strip()
              for f in (es.get("file_scopes") or es.get("files") or [])]
    scopes = [f for f in scopes if f]
    if any(_BACKEND_FILE_RX.search(f) or _BACKEND_WORD_RX.search(f) for f in scopes):
        return False
    paths = [f.split()[0] for f in scopes if re.search(r"\.\w{1,6}$", f.split()[0])]
    if any(not (_UI_FILE_RX.search(p) or is_test(p) or _FRONT_EXT_RX.search(p)) for p in paths):
        return False
    kinds = set((b or bounds_for(es)).get("kinds") or [])
    return "ui" in kinds and kinds <= {"ui", "test", "client"}


def is_test(path: str) -> bool:
    return bool(re.search(r"(\.spec\.|\.test\.|(^|/)tests?/|Tests?/|\.Tests?\.|_test\.|(^|/)test_)",
                          path or ""))


def _added(patch: str) -> list:
    return [ln[1:] for ln in (patch or "").splitlines()
            if ln.startswith("+") and not ln.startswith("+++")]


def endpoints_in(changes: list) -> list:
    """PURE. Endpoints ADDED by a PR (non-test source files only):
    [{method, path, file, name, tokens}]."""
    out = []
    for f in changes or []:
        fn = f.get("filename") or ""
        if is_test(fn) or not fn.endswith(_SRC_EXT):
            continue
        base = re.sub(r"\.[^.]+$", "", fn.rsplit("/", 1)[-1])
        for ln in _added(f.get("patch") or ""):
            for rx in _EP_RXS:
                m = rx.search(ln)
                if m:
                    out.append({"method": m.group(1).upper(),
                                "path": _norm_path(m.group(2) or ""), "file": fn, "name": base})
                    break
    for e in out:
        segs = [s for s in e["path"].split("/") if s]
        resource = {stem(w) for i, s in enumerate(segs) if i + 1 < len(segs)
                    and segs[i + 1] == "{}" for w in _camel(s)}
        trailing = segs[-1] if segs and segs[-1] != "{}" else ""
        act = {stem(w) for w in _camel(trailing) if len(w) >= 3} if trailing else set()
        act |= {stem(w) for w in _camel(e["name"]) if len(w) >= 3}
        e["tokens"] = sorted(act - resource - _GENERIC)
    return out


def diff_kinds(changes: list) -> dict:
    """PURE. {kind: [files]} a PR touches (endpoint = added route registrations)."""
    out: dict = {}
    for e in endpoints_in(changes):
        out.setdefault("endpoint", []).append(e["file"])
    for f in changes or []:
        fn = f.get("filename") or ""
        if is_test(fn):
            out.setdefault("test", []).append(fn)
        elif _UI_FILE_RX.search(fn):
            out.setdefault("ui", []).append(fn)
        if _MIG_FILE_RX.search(fn) and (f.get("status") == "added" or "CreateTable" in (
                f.get("patch") or "")):
            out.setdefault("migration", []).append(fn)
    return {k: sorted(set(v)) for k, v in out.items()}


def _step_tokens(es: dict) -> set:
    return tokens(f"{es.get('title') or ''} {_first_sentence(es.get('brief') or '')}") - _GENERIC


def match_score(ep: dict, es: dict, b: Optional[dict] = None) -> int:
    """PURE. How surely endpoint ep is step es's planned deliverable (0 = not)."""
    b = b or bounds_for(es)
    if "endpoint" not in (b.get("kinds") or []):
        return 0
    routes = [tuple(r) for r in b.get("routes") or []]
    for m, p in routes:
        if p == ep["path"] and (not m or m == ep["method"]):
            return 10
    text = f"{es.get('title') or ''} {_first_sentence(es.get('brief') or '')}"
    meth = {x.upper() for x in re.findall(r"\b" + _METHOD_RX + r"\b", text)}
    if meth and ep["method"] not in meth:
        return 0
    common = set(ep.get("tokens") or []) & _step_tokens(es)
    return (1 + len(common)) if common else 0


def owner_of(ep: dict, steps: list, *, repo: str, bounds: Optional[dict] = None) -> tuple:
    """PURE. (best step, score) among the steps of the same repo."""
    best, score = None, 0
    for s in steps or []:
        if (s.get("repo") or "").lower() != (repo or "").lower():
            continue
        sc = match_score(ep, s, (bounds or {}).get(int(s.get("id") or 0)))
        if sc > score:
            best, score = s, sc
    return best, score


def check_changes(es: dict, b: dict, pr_repo: str, pr_url: str, changes: list,
                  steps: list, *, bounds: Optional[dict] = None) -> list:
    """PURE. The bounds violations of ONE PR of step es: [{check, en, ar, pr, other?}]."""
    viol: list = []
    allowed = [r.lower() for r in b.get("repos") or []]
    kinds = set(b.get("kinds") or [])
    if pr_repo and allowed and pr_repo.lower() not in allowed:
        viol.append({"check": "repo", "pr": pr_url, "repo": pr_repo,
                     "en": f"opened a PR in {pr_repo} — this step may only change "
                           f"{', '.join(b['repos'])}",
                     "ar": f"فتحت PR بريبو مش إلها ({pr_repo}) — هالخطوة مسموحلها "
                           f"{'، '.join(b['repos'])} بس"})
    others = [s for s in steps or [] if int(s.get("id") or 0) != int(es.get("id") or 0)]
    for ep in endpoints_in(changes):
        label = f"{ep['method']} {ep['path']}"
        fname = ep["file"].rsplit("/", 1)[-1]
        own = match_score(ep, es, {**b, "kinds": ["endpoint"]}) if kinds & {"endpoint", "any"} \
            else 0
        other, sc = owner_of(ep, others, repo=pr_repo, bounds=bounds)
        if other is not None and sc >= max(2, own + 1):
            skipped = other.get("status") == "skipped"
            viol.append({"check": "other_step", "pr": pr_url, "other": int(other["id"]),
                         "other_title": other.get("title"), "endpoint": label,
                         "skipped": skipped,
                         "en": (f"adds {label} ({fname}) — that is the deliverable of "
                                f"{'the SKIPPED ' if skipped else ''}step «{other.get('title')}»"),
                         "ar": (f"زادت {label} ({fname}) — هاد شغل الخطوة «{other.get('title')}»"
                                + (" (اللي انتخطّت)" if skipped else ""))})
        elif not kinds & {"endpoint", "any"}:
            what_en = "tests" if kinds == {"test"} else "/".join(sorted(kinds - {"test"}))
            viol.append({"check": "kind", "pr": pr_url, "endpoint": label,
                         "en": f"a {what_en} step added the endpoint {label} ({fname})",
                         "ar": (f"خطوة {'اختبارات' if kinds == {'test'} else 'مش endpoint'} "
                                f"زادت endpoint ‏{label} ({fname})")})
    dk = diff_kinds(changes)
    if dk.get("migration") and not kinds & {"migration", "delete"}:
        viol.append({"check": "kind", "pr": pr_url,
                     "en": f"added storage/migrations ({', '.join(dk['migration'][:2])}) — "
                           "not this step's job",
                     "ar": f"زادت تخزين/migrations ({', '.join(dk['migration'][:2])}) — مش شغلها"})
    if dk.get("ui") and kinds == {"test"}:
        viol.append({"check": "kind", "pr": pr_url,
                     "en": f"a tests step changed UI files ({', '.join(dk['ui'][:2])})",
                     "ar": f"خطوة اختبارات غيّرت ملفات واجهة ({', '.join(dk['ui'][:2])})"})
    from initiatives import migration_guard as mg  # noqa: PLC0415 — B1/B4
    from initiatives import step_bounds_tools as sbt
    viol += (mg.violations(changes, pr_url) if mg.enabled() else []) + sbt.violations(
        es, changes, others, pr_url)
    # 2026-11-03 F3 (owner, acmev1 #80): one type defined twice in one PR → not done
    from initiatives import pr_hygiene  # noqa: PLC0415
    viol += pr_hygiene.duplicate_violations(changes, pr_url)
    from initiatives import test_guard  # noqa: PLC0415 — 2026-11-03: tests only on request
    return viol + test_guard.bounds_violations(changes, pr_url, b.get("tests_ok"))


def missing_deliverable(es: dict, b: dict, all_changes: list) -> list:
    """PURE. An endpoint step whose PR(s) add no endpoint at all (step 66 → #16 had only
    a client method; the endpoint landed in #17). A step that EXTENDS an existing
    endpoint (2026-11-02) is satisfied when its PR changes that endpoint's code —
    handler / DTO / response / query (endpoint_changes) — not only by a new route."""
    return bm.missing(es, b, all_changes)


# ── PURE: 18c delete steps are verified by the diff ──────────────────────

_TARGETS = (
    ("dbcontext", re.compile(r"db ?context", re.I), re.compile(r"dbcontext[^/]*\.\w+$", re.I)),
    ("migrations", re.compile(r"migrations?|مايغريشن", re.I),
     re.compile(r"(^|/)migrations?/", re.I)),
    ("entities", re.compile(r"\bentit(y|ies)\b", re.I), re.compile(r"(^|/)entities/", re.I)),
    ("connection_string", re.compile(r"connection ?string", re.I), None),
)


def delete_targets(es: dict) -> list:
    text = f"{es.get('title') or ''}\n{_first_sentence(es.get('brief') or '')}"
    out = [name for name, rx, _p in _TARGETS if rx.search(text)]
    for m in re.finditer(r"(?<![\w/])([\w\-/]+\.(?:cs|ts|py|js|json|sql|csproj))\b", text):
        out.append("file:" + m.group(1))
    return out


def delete_verified(es: dict, changes: list, head_files: Optional[list], read=None) -> dict:
    """PURE (read: path -> text|None). {verified, targets, gone, left}."""
    targets = delete_targets(es)
    gone, left = [], []
    removed = {f.get("filename") for f in changes or [] if f.get("status") == "removed"}
    files = list(head_files) if head_files is not None else None
    for t in targets:
        if t == "connection_string":
            still = []
            for f in [f for f in (files or []) if re.search(r"appsettings[^/]*\.json$", f)]:
                body = read(f) if read else None
                if body and re.search(r"\"ConnectionStrings\"\s*:\s*\{\s*\"", body):
                    still.append(f)
            dropped = any(re.search(r"ConnectionStrings|connectionString", ln)
                          for f in changes or [] for ln in (f.get("patch") or "").splitlines()
                          if ln.startswith("-"))
            if still or (files is None and not dropped):
                left.append({"target": t, "files": still})
            else:
                gone.append({"target": t, "how": "removed in the diff" if dropped
                             else "not in the config"})
            continue
        name = t[5:].rsplit("/", 1)[-1].lower() if t.startswith("file:") else ""
        pat = None if name else next(p for n, _rx, p in _TARGETS if n == t)

        def hit(f: str) -> bool:
            return bool((pat and pat.search(f)) or (name and f.lower().rsplit("/", 1)[-1] == name))
        if files is None:
            if any(hit(f) for f in removed):
                gone.append({"target": t, "how": "removed in the diff"})
            else:
                left.append({"target": t, "files": []})
            continue
        still = [f for f in files if hit(f)]
        if still:
            left.append({"target": t, "files": still[:8]})
        else:
            gone.append({"target": t, "how": "not in the repo any more"})
    return {"verified": bool(targets) and not left, "targets": targets, "gone": gone,
            "left": left}


def delete_violation(res: dict) -> list:
    if not res.get("targets") or res.get("verified"):
        return []
    parts = [f"{x['target']}: {', '.join(x.get('files') or []) or 'not removed in the diff'}"
             for x in res["left"]][:4]
    return [{"check": "delete", "pr": "",
             "en": "a delete step, but it is NOT gone — still there: " + "; ".join(parts)
                   + " (marked obsolete / excluded from the build is not deleted)",
             "ar": "خطوة حذف، بس الشي لسا موجود: " + "؛ ".join(parts)
                   + " (تعليمه obsolete أو استثناؤه من البناء مش حذف)"}]


# ── PURE: cards ──────────────────────────────────────────────────────────

# ── PURE: 17 dependants of a skipped / failed step ───────────────────────

def _norm_title(t: str) -> str:
    return re.sub(r"\s+", " ", (t or "").strip().lower())


_WEAK = {stem(w) for w in ("step", "steps", "add", "list", "get", "create", "funnel", "page",
                           "save", "edit", "front", "back", "endpoint", "test", "tests", "isolation",
                           "academy", "academyid", "scoped", "claim", "client", "dialog")}


def dependants(es: dict, steps: list, *, bounds: Optional[dict] = None) -> list:
    """PURE. Not-yet-done steps that need es: [{id, title, why}] (explicit deps +
    transitive, contract consumers, same capability)."""
    me = _norm_title(es.get("title"))
    pending = [s for s in steps or [] if int(s.get("id") or 0) != int(es.get("id") or 0)
               and s.get("status") in ("planned", "dispatched", "executing", "blocked", "failed")]
    out: dict = {}
    frontier = {me}
    while frontier:
        nxt = set()
        for s in pending:
            sid = int(s["id"])
            if sid in out:
                continue
            deps = {_norm_title(d) for d in s.get("depends_on") or []}
            if deps & frontier:
                out[sid] = {"id": sid, "title": s.get("title"),
                            "why": "explicit" if me in deps else "transitive"}
                nxt.add(_norm_title(s.get("title")))
        frontier = nxt
    b = (bounds or {}).get(int(es.get("id") or 0)) or bounds_for(es)
    routes = {p for _m, p in (b.get("routes") or []) if p}
    hyph = re.findall(r"\b[a-z]+-[a-z]+\b", (es.get("title") or "").lower())
    repo_words = {stem(w) for w in _camel(es.get("repo") or "")}
    core = {stem(w) for w in _camel(es.get("title") or "") if len(w) >= 3} - _GENERIC - _WEAK \
        - repo_words
    for s in pending:
        sid = int(s["id"])
        if sid in out:
            continue
        text = f"{s.get('title') or ''}\n{s.get('brief') or ''}"
        if (routes and any(p in routes for _m, p in routes_of(text))) or \
                any(h in text.lower() for h in hyph):
            out[sid] = {"id": sid, "title": s.get("title"), "why": "consumer"}
        elif core and core & (tokens(s.get("title") or "") - _WEAK) and \
                len(core & tokens(text)) >= min(2, len(core)):
            out[sid] = {"id": sid, "title": s.get("title"), "why": "capability"}
    order = {int(s["id"]): i for i, s in enumerate(steps or [])}
    return sorted(out.values(), key=lambda d: order.get(d["id"], 0))


# ── PURE: 18 hygiene ─────────────────────────────────────────────────────

def is_ours(pr: dict) -> bool:
    user = str(pr.get("user") or "").lower()
    return user.endswith("[bot]") and BOT_HINT in user and \
        str(pr.get("head") or "").startswith(BRANCH_PREFIX)


def zombies(open_prs: list, steps: list, branch_of: Optional[dict] = None,
            related: Optional[dict] = None) -> list:
    """PURE. Our open PRs not linked to a LIVE step: [{url, number, repo, step, why,
    replacement}]. branch_of: head branch -> step id (from the steps' specs).
    2026-11-01 (owner): a PR linked to NO step of the project counts only when
    related[url] says why it is this project's (one of its specs' PRs / it touches
    the goal's files) — Squad's old unrelated PRs (Stripe, CRM, SEO…) never block
    "clean"; they go to the stale-PR triage card (initiatives/pr_triage.py)."""
    live, recorded = set(), {}
    for s in steps or []:
        for u in s.get("pr_urls") or []:
            recorded[u] = s
            if s.get("status") in LIVE:
                live.add(u)
    from initiatives import no_merge  # noqa: PLC0415 — 📌 kept open after «بلا merge»: not a zombie
    live |= no_merge.kept_open(steps)
    out = []
    for p in open_prs or []:
        if not is_ours(p) or p.get("html_url") in live:
            continue
        sid = (branch_of or {}).get(p.get("head"))
        st = next((s for s in steps or [] if int(s.get("id") or 0) == int(sid or 0)), None)
        rec = recorded.get(p.get("html_url"))
        if rec is not None:
            why = f"its step «{rec.get('title')}» is {rec.get('status')}"
            st = rec
        elif st is not None:
            mine = ", ".join("#" + u.rsplit("/", 1)[-1] for u in st.get("pr_urls") or []) or "none"
            why = (f"a second PR on the branch of step «{st.get('title')}» (its PR {mine} is "
                   f"{st.get('status')})")
        elif (related or {}).get(p.get("html_url")):
            why = related[p.get("html_url")]
        else:
            continue
        out.append({"url": p.get("html_url"), "number": p.get("number"), "repo": p.get("repo"),
                    "step": int(st["id"]) if st else None,
                    "replacement": [u for u in (st or {}).get("pr_urls") or []
                                    if u != p.get("html_url")], "why": why})
    return out


_CLASS_RX = re.compile(r"^\s*(?:public |internal |export |sealed |static |partial |abstract )*"
                       r"(?:class|record|interface|enum)\s+([A-Z]\w+)", re.M)
_CLIENT_CLASS_RX = re.compile(r"^\s*(?:public |internal |export |sealed |partial )*class\s+"
                              r"([A-Z]\w*Client)\b", re.M)
_OBSOLETE_RX = re.compile(r"\[Obsolete\b|@deprecated\b|@Deprecated\b")
# a TYPE marked obsolete (the attribute right before the class), not one obsolete member
_TYPE_OBSOLETE_RX = re.compile(
    r"(\[Obsolete\b[^\]]*\]\s*(\[[^\]]*\]\s*)*(public |internal |sealed |static |partial |"
    r"abstract )*(class|record|interface|enum)\b|@deprecated\b[^\n]*\n(\s*\*[^\n]*\n)*\s*\*/\s*"
    r"export (class|interface))")
_STATIC_FN_RX = re.compile(r"\bpublic static [\w<>\[\],? ]+?\s(\w+)\s*\(\s*this\b")


def system_aliases(projects: Iterable[str], own: Iterable[str] = ()) -> dict:
    """PURE. external system name -> alias words (tenant prefix + generic words dropped):
    'Acme Backend V1' -> ('v1',), 'Acme AI Project' -> ('ai', 'project')."""
    names = [n for n in projects if n]
    own_l = {o.lower() for o in own}
    common: dict = {}
    for n in names:
        for w in {w.lower() for w in _camel(n)}:
            common[w] = common.get(w, 0) + 1
    drop = {w for w, c in common.items() if c >= max(2, len(names) // 2)} | {
        "backend", "app", "server", "service", "api", "front", "frontend", "web", "main",
        "page", "landing"}
    out = {}
    for n in names:
        if n.lower() in own_l:
            continue
        al = tuple(w for w in (x.lower() for x in _camel(n)) if w not in drop)
        if al:
            out[n] = al
    return out


def _has_seq(words: list, seq: tuple) -> bool:
    k = len(seq)
    return any(tuple(words[i:i + k]) == seq for i in range(len(words) - k + 1))


def system_of(path: str, cls: str, aliases: dict) -> str:
    dir_words = [w.lower() for w in _camel(path.rsplit("/", 1)[0])]
    cls_words = [w.lower() for w in _camel(cls)]
    for words in (dir_words, cls_words):
        hits = [n for n, al in aliases.items() if _has_seq(words, al)]
        if hits:
            return max(hits, key=lambda n: len(aliases[n]))
    return ""


def duplicate_clients(files: dict, aliases: dict) -> list:
    """PURE. files: path -> text. [{system, clients:[{class, file, lines, obsolete}]}]
    where one external system has more than one client class."""
    by: dict = {}
    for path, body in (files or {}).items():
        if is_test(path):
            continue
        for m in _CLIENT_CLASS_RX.finditer(body or ""):
            cls = m.group(1)
            if re.match(r"^(Fake|Mock|Stub|Test)", cls):
                continue
            sysn = system_of(path, cls, aliases)
            if sysn:
                by.setdefault(sysn, []).append({
                    "class": cls, "file": path, "lines": len((body or "").splitlines()),
                    "obsolete": bool(_TYPE_OBSOLETE_RX.search(body or ""))})
    return [{"system": k, "clients": v} for k, v in sorted(by.items()) if len(v) > 1]


def _compile_removed(files: dict) -> list:
    out = []
    for path, body in (files or {}).items():
        if path.endswith(".csproj"):
            base = path.rsplit("/", 1)[0] + "/" if "/" in path else ""
            for m in re.finditer(r"<Compile\s+Remove=\"([^\"]+)\"", body or ""):
                out.append(base + m.group(1).replace("\\", "/"))
    return out


def _glob_hit(path: str, pat: str) -> bool:
    rx = re.escape(pat).replace(r"\*\*/", "(.*/)?").replace(r"\*\*", ".*").replace(r"\*", "[^/]*")
    return bool(re.fullmatch(rx, path))


def dead_code(files: dict, added: Iterable[str], keep: Iterable[str] = ()) -> list:
    """PURE. Files ADDED by the project's PRs that nothing uses: [{file, lines, why}] —
    excluded from the build, marked obsolete, or no other live non-test file (sources,
    templates, json configs) names a type it declares and no framework convention uses it
    (convention_use). keep: paths the owner said are not dead («📌 مش ميت، خلّيه»)."""
    removed = _compile_removed(files)
    keep = set(keep or ())
    src = {p: b for p, b in (files or {}).items() if p.endswith(_SRC_EXT) and not is_test(p)}
    refs = {p: b for p, b in (files or {}).items() if p.endswith(dc.REF_EXT) and not is_test(p)}

    def dead_marked(p: str, b: str) -> str:
        if any(_glob_hit(p, r) for r in removed):
            return "excluded from the build"
        return "marked obsolete" if _TYPE_OBSOLETE_RX.search(b or "") else ""
    out = []
    for p in sorted(set(added) - keep):
        body = src.get(p)
        if body is None:
            continue
        lines = len(body.splitlines())
        why = dead_marked(p, body)
        if why:
            out.append({"file": p, "lines": lines, "why": why})
            continue
        types = set(_CLASS_RX.findall(body)) | set(_STATIC_FN_RX.findall(body))
        if not types:
            continue
        others = {q: o for q, o in {**src, **refs}.items()
                  if q != p and (q in refs or not dead_marked(q, o))}
        rx = re.compile(r"\b(" + "|".join(map(re.escape, types)) + r")\b")
        used = any(rx.search(o or "") for o in others.values())
        if not used and not dc.convention_use(p, body, others):
            out.append({"file": p, "lines": lines,
                        "why": "nothing references " + ", ".join(sorted(types))[:120]})
    return out


def hygiene_verdict(rep: dict, *, max_dead: Optional[int] = None) -> dict:
    max_dead = max_dead_lines() if max_dead is None else max_dead
    dead_lines = sum(d["lines"] for d in rep.get("dead") or [])
    reasons = []
    if rep.get("zombies"):
        reasons.append(f"{len(rep['zombies'])} open Squad PR(s) not linked to a live step")
    if rep.get("duplicates"):
        reasons.append(f"{len(rep['duplicates'])} external system(s) with duplicate clients")
    if dead_lines > max_dead:
        reasons.append(f"{dead_lines} dead lines (> {max_dead})")
    if rep.get("unverified_deletes"):
        reasons.append(f"{len(rep['unverified_deletes'])} delete step(s) not verified")
    return {"ok": not reasons, "dead_lines": dead_lines, "reasons": reasons}


def hygiene_report(steps: list, open_prs: list, branch_of: dict, repo_files: dict,
                   added_by_repo: dict, aliases: dict, deletes: Optional[list] = None,
                   related: Optional[dict] = None, kept: Iterable[str] = ()) -> dict:
    """PURE. repo_files: repo -> {path: text}; added_by_repo: repo -> [paths the
    project's PRs added]; kept: 'repo:path' the owner marked «مش ميت» (never dead)."""
    dups, dead = [], []
    kept = {str(k).lower() for k in kept or ()}
    for repo, files in (repo_files or {}).items():
        added = set(added_by_repo.get(repo) or [])
        for d in duplicate_clients({p: b for p, b in files.items() if p in added}, aliases):
            dups.append({**d, "repo": repo})
        keep = {p for p in added if f"{repo}:{p}".lower() in kept}
        dead += [{**x, "repo": repo} for x in dead_code(files, added, keep)]
    return {"zombies": zombies(open_prs, steps, branch_of, related), "duplicates": dups,
            "dead": dead,
            "unverified_deletes": [d for d in deletes or [] if not d.get("verified")]}


def supersede_plan(steps: list, open_prs: list, branch_of: dict) -> list:
    """PURE. Which of OUR open PRs to close: [{url, repo, number, replacement, step, why}] —
    an older PR of a step that has a NEWER PR now (retried / superseded), or a second PR
    on the branch of a step whose own PR is recorded. Never a step's current PR, never
    without a replacement to link, never someone else's PR."""
    out = []
    current = {u for s in steps for u in s.get("pr_urls") or []}
    by_url = {p.get("html_url"): p for p in open_prs or []}
    for s in steps:
        for old in s.get("_superseded") or []:
            p = by_url.get(old)
            new = [u for u in s.get("pr_urls") or [] if u != old]
            if p and is_ours(p) and new and old not in current:
                out.append({"url": old, "repo": p.get("repo"), "number": p.get("number"),
                            "replacement": new[0], "step": int(s["id"]),
                            "why": "the step was redone"})
        # 2026-11-03 F1: the owner approved a re-plan that DROPPED this step (its work is
        # pointless now) — its PR is closed without a replacement, the reason linked
        for old, why in (s.get("_replan_dropped") or {}).items():
            p = by_url.get(old)
            if p and is_ours(p) and old not in current and s.get("status") == "skipped" and \
                    old not in {o["url"] for o in out}:
                out.append({"url": old, "repo": p.get("repo"), "number": p.get("number"),
                            "replacement": "", "step": int(s["id"]), "why": why})
    seen = {o["url"] for o in out}
    for p in open_prs or []:
        u = p.get("html_url")
        if u in seen or u in current or not is_ours(p):
            continue
        sid = (branch_of or {}).get(p.get("head"))
        s = next((x for x in steps if int(x.get("id") or 0) == int(sid or 0)), None)
        if s and s.get("pr_urls") and not bm.keep_new_pr(s, p):
            out.append({"url": u, "repo": p.get("repo"), "number": p.get("number"),
                        "replacement": s["pr_urls"][0], "step": int(s["id"]),
                        "why": "a second PR on the step's branch"})
    return bm.safe_plan(out, open_prs, steps)


def close_comment(item: dict, step_title: str) -> str:
    if not item.get("replacement"):
        return (f"_Squad: closing this PR — step «{step_title[:120]}»: {item['why']}. "
                "Nothing is deleted; the branch stays._")
    return (f"_Squad: closing this PR — superseded by {item['replacement']} (step "
            f"«{step_title[:120]}»: {item['why']}). Nothing is deleted; the branch stays._")


def files_from_tarball(blob: bytes) -> dict:
    """path -> text of a GitHub tarball (source / config files only)."""
    import io  # noqa: PLC0415
    import tarfile  # noqa: PLC0415
    out = {}
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:*") as tf:
        for m in tf.getmembers():
            if not m.isfile() or m.size > 600_000:
                continue
            path = m.name.split("/", 1)[1] if "/" in m.name else m.name
            if not (path.endswith(_SRC_EXT) or path.endswith((".csproj",) + dc.REF_EXT)):
                continue
            f = tf.extractfile(m)
            if f is not None:
                out[path] = f.read().decode("utf-8", "replace")
    return out


# ── DB / GitHub glue (never raise) ───────────────────────────────────────

def _db():
    from initiatives import store  # noqa: PLC0415
    return store._db()


def record_sql(cur, epic_id: int, es_id: int, sp: dict) -> None:
    """At split time (plan_store._spec_rows, same transaction): the step's bounds."""
    import json  # noqa: PLC0415
    cur.execute("INSERT INTO epic_events (epic_id, kind, data_json) VALUES (%s, %s, %s)",
                (int(epic_id), EV_BOUNDS, json.dumps({"epic_spec": int(es_id), **bounds_for(sp)},
                                                     ensure_ascii=False)))


def _events(epic_ids: Iterable[int], kind: str, *, strict: bool = False) -> list:
    try:
        from initiatives import plan_store  # noqa: PLC0415
        out = []
        for r in plan_store.events_for(sorted({int(i) for i in epic_ids if i}), kind) or []:
            d = r.get("data_json") or {}
            if isinstance(d, str):
                import json  # noqa: PLC0415
                d = json.loads(d)
            out.append({**(d if isinstance(d, dict) else {}), "_ts": r.get("ts"),
                        "_epic": r.get("epic_id")})
        return out
    except Exception as e:  # noqa: BLE001
        log.debug("step_bounds_events_failed", kind=kind, error=str(e)[:160])
        if strict:
            raise
        return []


def recorded_bounds(steps: list) -> dict:
    """epic_spec id -> bounds (recorded at split; derived the same way for older steps)."""
    rec = {}
    for ev in _events({s.get("epic_id") for s in steps}, EV_BOUNDS):
        rec[int(ev.get("epic_spec") or 0)] = ev
    return {int(s["id"]): rec.get(int(s["id"])) or bounds_for(s) for s in steps if s.get("id")}


def _exceptions(es: dict) -> set:
    return {str(ev.get("key") or "") for ev in _events([es.get("epic_id")], EV_EXCEPTION)
            if int(ev.get("epic_spec") or 0) == int(es["id"])}


def pr_hold(es_id: int, project: Optional[dict]) -> str:
    """gate_guard.pr_hold: '' = may open; else the held error. A step's PR in a repo the
    step is not assigned to is NOT opened (recorded; the tick shows ONE card)."""
    if not es_id or not project:
        return ""
    try:
        row = _db().fetch_one(
            "SELECT s.*, e.tenant_id, e.initiative_id FROM epic_specs s JOIN epics e ON "
            "e.id = s.epic_id WHERE s.id = %s", (int(es_id),)) or {}
        if not row:
            return ""
        b = recorded_bounds([row]).get(int(es_id)) or {}
        repo = str((project or {}).get("name") or "")
        allowed = [r.lower() for r in b.get("repos") or []]
        if not repo or not allowed or repo.lower() in allowed:
            return ""
        if f"repo:{repo.lower()}" in _exceptions(row):
            return ""
        held = [ev for ev in _events([row["epic_id"]], EV_PR_HELD)
                if int(ev.get("epic_spec") or 0) == int(es_id)
                and str(ev.get("repo") or "").lower() == repo.lower()
                and ev.get("spec_id") == row.get("spec_id")]
        if not held:
            from initiatives import plan_store  # noqa: PLC0415
            plan_store.event(row["epic_id"], EV_PR_HELD, {
                "epic_spec": int(es_id), "repo": repo, "project_id": (project or {}).get("id"),
                "spec_id": row.get("spec_id"), "allowed": b.get("repos")})
        log.warning("project_pr_held_step_bounds", epic_spec=int(es_id), repo=repo,
                    allowed=b.get("repos"))
        from initiatives.gate_guard import HELD_PREFIX  # noqa: PLC0415
        return (f"{HELD_PREFIX}: step bounds — this step may only change "
                f"{', '.join(b.get('repos') or [])}, not {repo}")
    except Exception as e:  # noqa: BLE001
        log.warning("step_bounds_pr_hold_failed", epic_spec=es_id, error=str(e)[:200])
        return ""


def _checked(es: dict, *, strict: bool = False) -> bool:
    urls = sorted(es.get("pr_urls") or [])
    return any(int(ev.get("epic_spec") or 0) == int(es["id"]) and sorted(ev.get("prs") or [])
               == urls for ev in _events([es.get("epic_id")], EV_CHECKED, strict=strict))


def _head_files(tenant_id: str, pr_url: str) -> Optional[list]:
    """The PR head's file list (GET tree). None = unavailable."""
    m = re.search(r"github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)", pr_url or "")
    if not m:
        return None
    try:
        from identity.github_token import get_github_token  # noqa: PLC0415
        from initiatives.inventory_signals import _gh_get  # noqa: PLC0415
        tok = get_github_token(tenant_id, m.group(1)) or ""
        if not tok:
            return None
        pr = _gh_get(f"https://api.github.com/repos/{m.group(1)}/pulls/{m.group(2)}", tok, {})
        if pr.status_code != 200:
            return None
        sha = ((pr.json() or {}).get("head") or {}).get("sha")
        r = _gh_get(f"https://api.github.com/repos/{m.group(1)}/git/trees/{sha}", tok,
                    {"recursive": "1"}, timeout=20.0)
        if r.status_code != 200:
            return None
        return [t["path"] for t in (r.json() or {}).get("tree") or [] if t.get("type") == "blob"]
    except Exception as e:  # noqa: BLE001
        log.info("step_bounds_head_tree_failed", pr=pr_url[:120], error=str(e)[:160])
        return None


def check_step(tenant_id: str, es: dict, steps: list, *, fetch=None, head=None) -> dict:
    """{checked, violations, unverified, delete?}. Never raises."""
    out: dict = {"checked": False, "violations": [], "unverified": []}
    try:
        from initiatives import constraints  # noqa: PLC0415
        fetch = fetch or (lambda u: constraints.pr_changes(tenant_id, u))
        bounds = recorded_bounds(list(steps) + [es])
        b = bounds.get(int(es["id"])) or bounds_for(es)
        from initiatives import test_guard  # noqa: PLC0415 — 2026-11-03
        b = {**b, "tests_ok": test_guard.requested_for_step(tenant_id, es)}
        all_changes: list = []
        for u in es.get("pr_urls") or []:
            ch = fetch(u)
            if ch is None:
                out["unverified"].append(u)
                continue
            all_changes += ch
            repo = constraints._repo_of_pr(tenant_id, u, es.get("repo") or "")
            out["violations"] += check_changes(es, b, repo, u, ch, steps, bounds=bounds)
        exc = _exceptions(es)
        seen_repo = {str(v.get("repo") or "").lower() for v in out["violations"]
                     if v["check"] == "repo"}
        for ev in _events([es.get("epic_id")], EV_PR_HELD):
            rp = str(ev.get("repo") or "").lower()
            if int(ev.get("epic_spec") or 0) == int(es["id"]) and rp not in seen_repo and \
                    f"repo:{rp}" not in exc:
                seen_repo.add(rp)
                out["violations"].append({
                    "check": "repo", "pr": "", "repo": ev.get("repo"),
                    "en": f"wanted to open a PR in {ev.get('repo')} — held (not opened): this "
                          f"step may only change {', '.join(b.get('repos') or [])}",
                    "ar": f"كانت بدها تفتح PR بـ{ev.get('repo')} — وقّفه Squad (ما انفتح): هالخطوة "
                          f"مسموحلها {'، '.join(b.get('repos') or [])} بس"})
        if not out["unverified"]:
            out["violations"] += missing_deliverable(es, b, all_changes)
            if "delete" in (b.get("kinds") or []):
                urls = es.get("pr_urls") or []
                files = (head or (lambda u: _head_files(tenant_id, u)))(urls[0]) if urls else None
                out["delete"] = delete_verified(es, all_changes, files)
                out["violations"] += delete_violation(out["delete"])
        if "accept" in exc:
            out["violations"] = []
        out["checked"] = not out["unverified"]
    except Exception as e:  # noqa: BLE001
        log.warning("step_bounds_check_failed", epic_spec=es.get("id"), error=str(e)[:300])
    return out


async def on_finished(tenant_id: str, ini: dict, es: dict, steps: list, *, ask: bool = True,
                      fetch=None, head=None) -> dict:
    """A step reached 'pr_open': bounds check. Violation → NOT done (blocked) + ONE card;
    a step whose deliverable landed here is told too. Once per PR set. Never raises."""
    out: dict = {"held": False}
    if es.get("status") != "pr_open" or _checked(es):
        return out
    try:
        import asyncio  # noqa: PLC0415

        from initiatives import constraints, plan_store  # noqa: PLC0415
        res = await asyncio.to_thread(check_step, tenant_id, es, steps, fetch=fetch, head=head)
        res["violations"] = bm.proven(res["violations"])
        if not res["checked"] and not res["violations"]:
            return out      # GitHub unavailable: no record — the next tick checks again
        plan_store.event(es["epic_id"], EV_CHECKED, {
            "epic_spec": int(es["id"]), "prs": sorted(es.get("pr_urls") or []), "rules": 2,
            "violations": [{k: v.get(k) for k in ("check", "pr", "other", "endpoint", "repo")}
                           for v in res["violations"]][:10]})
        for v in res["violations"]:
            other = next((s for s in steps if v.get("other") and
                          int(s.get("id") or 0) == v["other"]), None)
            if other:
                plan_store.event(other["epic_id"], EV_ELSEWHERE, {
                    "epic_spec": v["other"], "in_step": int(es["id"]), "pr": v.get("pr"),
                    "endpoint": v.get("endpoint")})
        out["violations"] = res["violations"]
        if not res["violations"]:
            return out
        from initiatives.step_bounds_recheck import card_ctx  # noqa: PLC0415
        proj, goal = card_ctx(tenant_id, es, ini)
        en, ar = bounds_card(str(es.get("title") or ""), res["violations"], project=proj, goal=goal,
                             step_n=bm.step_no(tenant_id, es, ini))
        viol = [{"id": 0, "label": "step bounds", "label_ar": "حدود الخطوة", "text": v["en"],
                 **v, "evidence": v.get("evidence") or [v.get("pr") or ""]} for v in res["violations"]]
        held = await constraints.block_step(tenant_id, ini, es, viol, en, ar, ask=False)
        out.update(held)
        if held.get("held") and ask:
            out["question"] = await bm.ask_once(
                tenant_id=tenant_id, initiative=ini, question=en, question_ar=ar,
                subject_key=str(es["id"]),
                snapshot_extra={SNAP_KEY: {"violations": res["violations"][:10],
                                           "prs": es.get("pr_urls") or []}})
        log.warning("project_step_out_of_bounds", tenant_id=tenant_id, initiative_id=ini["id"],
                    epic_spec=int(es["id"]), checks=[v["check"] for v in res["violations"]])
    except Exception as e:  # noqa: BLE001
        log.warning("step_bounds_on_finished_failed", epic_spec=es.get("id"), error=str(e)[:300])
    return out


def merge_allowed(es: dict) -> bool:
    """merge_sync gate: an open PR set is not merged-done before its bounds check."""
    if not es.get("epic_id") or not es.get("pr_urls"):
        return True
    try:
        from initiatives import env_run  # noqa: PLC0415 — B2: not merged-done before the owner's run
        return _checked(es, strict=True) and env_run.merge_allowed(es)
    except Exception as e:  # noqa: BLE001 — fail open: a merge is never stuck on a read
        log.warning("step_bounds_merge_gate_failed", epic_spec=es.get("id"), error=str(e)[:200])
        return True


# ── 17: holds after a skip / failure ─────────────────────────────────────

def open_holds(steps: list) -> list:
    """[{epic_spec, held:[ids], question}] not yet released."""
    eids = {s.get("epic_id") for s in steps}
    rel = {(int(ev.get("epic_spec") or 0), str(ev.get("question") or ""))
           for ev in _events(eids, EV_RELEASED)}
    return [ev for ev in _events(eids, EV_HELD)
            if (int(ev.get("epic_spec") or 0), str(ev.get("question") or "")) not in rel]


def held_ids(steps: list) -> set:
    return {int(i) for h in open_holds(steps) for i in h.get("held") or []}


def unreleased_skips(steps: list) -> set:
    """Titles (lower-cased) of skipped/failed steps whose dependants are still held — they
    do NOT satisfy a dependency."""
    ids = {int(h.get("epic_spec") or 0) for h in open_holds(steps)}
    return {(s.get("title") or "").strip().lower() for s in steps if int(s.get("id") or 0) in ids}


async def hold_dependants(tenant_id: str, ini: dict, es: dict, steps: list, how: str, *,
                          ask: bool = True) -> dict:
    """es was skipped / failed / cancelled: hold every dependant + ONE card. Never raises."""
    out: dict = {"held": []}
    try:
        deps = dependants(es, steps, bounds=recorded_bounds(steps))
        if not deps:
            return out
        if any(int(h.get("epic_spec") or 0) == int(es["id"]) for h in open_holds(steps)):
            return {"held": [], "already": True}
        if any(int(r.get("epic_spec") or 0) == int(es["id"]) and r.get("spec_id") == es.get(
                "spec_id") for r in _events([es.get("epic_id")], EV_RELEASED)):
            return {"held": [], "decided": True}     # the owner already decided this one
        from initiatives import approvals, plan_store  # noqa: PLC0415
        from initiatives.step_bounds_recheck import card_ctx  # noqa: PLC0415
        proj, goal = card_ctx(tenant_id, es, ini)
        en, ar = dependants_card(es, deps, how, project=proj, goal=goal)
        qid = None
        if ask:
            qid = await approvals.ask_open_question(
                tenant_id=tenant_id, initiative=ini, question=en, question_ar=ar,
                asked_by="squad", subject_kind="epic_spec", subject_key=str(es["id"]),
                snapshot_extra={DEP_KEY: {"how": how, "held": [d["id"] for d in deps],
                                          "deps": deps[:20]}})
        plan_store.event(es["epic_id"], EV_HELD, {"epic_spec": int(es["id"]), "how": how,
                                                  "held": [d["id"] for d in deps],
                                                  "spec_id": es.get("spec_id"),
                                                  "question": str(qid or "")})
        out.update(held=[d["id"] for d in deps], deps=deps, question=qid, en=en, ar=ar)
        log.warning("project_dependants_held", tenant_id=tenant_id, initiative_id=ini["id"],
                    epic_spec=int(es["id"]), how=how, held=out["held"][:20])
    except Exception as e:  # noqa: BLE001
        log.warning("step_bounds_hold_failed", epic_spec=es.get("id"), error=str(e)[:300])
    return out


_RETRY_RX = re.compile(r"^\s*(retry|try again|🔁|جرّب|جرب|عيد|أعد المحاولة)", re.I)
_SKIP_ALL_RX = re.compile(r"^\s*(skip|⏭️|تخط|اتركهم|ما بدنا)", re.I)
_ACCEPT_RX = re.compile(r"^\s*(accept( as is)?|accepted|مقبول(ة)?( هيك)?|اقبلها|استثناء|exception)"
                        r"\s*[.!✅]*\s*$", re.I)


def on_answer(tenant_id: str, initiative_id: str, question: dict, answer: str,
              user_id: str) -> Optional[dict]:
    """execution.on_answer for a bounds / dependants card. None = not ours. Never raises."""
    try:
        from initiatives import plan_store, store  # noqa: PLC0415
        snap = store._load(question.get("raci_snapshot")) or {}
        es_id = int(question.get("subject_key") or 0)
        if not (snap.get(SNAP_KEY) or snap.get(DEP_KEY)):
            return None
        es = plan_store.epic_spec(tenant_id, es_id) or {}
        if not es:
            return None
        if snap.get(SNAP_KEY):
            if (snap[SNAP_KEY].get("recheck") or {}).get("ok") and not _RETRY_RX.match(answer or ""):
                # 2026-11-02: Squad's own re-check already cleared the step (recheck()) —
                # the owner's ✅ closes the card; no exception is recorded (none was needed)
                _db().execute("UPDATE epic_specs SET status = 'pr_open', updated_at = now() WHERE "
                              "id = %s AND status = 'blocked'", (es_id,))
                return {"bounds_recheck_ok": es_id}
            if not _ACCEPT_RX.match(answer or ""):
                return None            # 🔧 retry / ✏️ change → the default path
            # a held-PR card (step still running): back to 'dispatched', finalize opens the PR
            back = "dispatched" if snap[SNAP_KEY].get("finalize_sid") else "pr_open"
            _db().execute("UPDATE epic_specs SET status = %s, updated_at = now() WHERE "
                          "id = %s AND status = 'blocked'", (back, es_id))
            keys = ["accept"] + [f"repo:{str(v.get('repo') or '').lower()}"
                                 for v in snap[SNAP_KEY].get("violations") or []
                                 if v.get("check") == "repo" and v.get("repo")]
            for k in keys:
                plan_store.event(es["epic_id"], EV_EXCEPTION, {
                    "epic_spec": es_id, "key": k, "by": user_id, "question": question.get("id")})
            plan_store.record_note(
                tenant_id=tenant_id, initiative_id=initiative_id, user_id=user_id,
                title=(f"Exception: the step «{str(es.get('title'))[:120]}» accepted outside its "
                       "bounds")[:300], source=f"bounds:{es_id}", decision_type="decision")
            if snap[SNAP_KEY].get("finalize_sid"):
                from initiatives import step_bounds_held  # noqa: PLC0415
                step_bounds_held.refinalize(tenant_id, str(snap[SNAP_KEY]["finalize_sid"]),
                                            question.get("id"))
            return {"bounds_exception": es_id}
        hold = snap[DEP_KEY]
        held = [int(i) for i in hold.get("held") or []]
        rel = {"epic_spec": es_id, "question": str(question.get("id") or ""), "by": user_id,
               "spec_id": es.get("spec_id")}
        if _RETRY_RX.match(answer or ""):
            record_superseded(es, "retried after its dependants were held")
            plan_store.update_epic_spec(tenant_id, es_id, status="planned", spec_id=None)
            plan_store.event(es["epic_id"], EV_RELEASED, {**rel, "how": "retry"})
            return {"dependants": "retry", "epic_spec": es_id}
        if _SKIP_ALL_RX.match(answer or ""):
            from initiatives import execution  # noqa: PLC0415
            if es.get("status") != "skipped":
                execution.mark_skipped(tenant_id, es_id, es.get("brief") or "")
            for i in held:
                d = plan_store.epic_spec(tenant_id, i) or {}
                if d.get("status") in ("planned", "blocked", "failed"):
                    execution.mark_skipped(tenant_id, i, (d.get("brief") or "") + (
                        f"\n\nSkipped by the decision-maker together with «{es.get('title')}» "
                        f"(decision #{question.get('id')})."))
            plan_store.event(es["epic_id"], EV_RELEASED, {**rel, "how": "skip", "skipped": held})
            return {"dependants": "skipped", "skipped": held}
        # ✏️ re-plan: the goal's check-in is redone with the owner's words (done steps stay;
        # the stopped step is replaced by the new split → recorded as skipped, never re-asked)
        if es.get("status") in ("failed", "blocked"):
            from initiatives import execution  # noqa: PLC0415
            execution.mark_skipped(tenant_id, es_id, (es.get("brief") or "") + (
                f"\n\nReplaced by a re-plan of the goal (decision #{question.get('id')})."))
        if es.get("phase_id"):
            plan_store.event(es["epic_id"], EV_REPLAN, {
                "milestone": int(es["phase_id"]), "epic_spec": es_id, "by": user_id,
                "note": (f"«{es.get('title')}» was {hold.get('how')} and NOT built; its dependants "
                         f"were held. The decision-maker asks: {(answer or '')[:800]}")})
            _db().execute("UPDATE epic_phases SET checkin_state = NULL WHERE id = %s",
                          (int(es["phase_id"]),))
        plan_store.event(es["epic_id"], EV_RELEASED, {**rel, "how": "replan"})
        return {"dependants": "replan", "epic_spec": es_id}
    except Exception as e:  # noqa: BLE001
        log.warning("step_bounds_answer_failed", error=str(e)[:300])
        return None


def replan_note(m: dict) -> str:
    try:
        notes = [ev for ev in _events([m.get("epic_id")], EV_REPLAN)
                 if int(ev.get("milestone") or 0) == int(m["id"])]
        return str(notes[-1].get("note") or "") if notes else ""
    except Exception as e:  # noqa: BLE001
        log.debug("step_bounds_replan_note_failed", error=str(e)[:160])
        return ""


# ── 18a: superseded PRs are closed (ours only) ───────────────────────────

def record_superseded(es: dict, why: str, *, dropped: bool = False) -> None:
    """A step is redone (🔁 / 🔧 / a fresh spec): remember its current PRs + spec.
    dropped=True (2026-11-03): an approved re-plan removed the step — the janitor closes
    its PR without a replacement."""
    try:
        if not es.get("pr_urls") and not es.get("spec_id"):
            return
        from initiatives import plan_store  # noqa: PLC0415
        plan_store.event(es["epic_id"], EV_SUPERSEDED, {
            "epic_spec": int(es["id"]), "prs": list(es.get("pr_urls") or []),
            "spec_id": es.get("spec_id"), "why": why, **({"replan_dropped": True}
                                                         if dropped else {})})
    except Exception as e:  # noqa: BLE001
        log.debug("step_bounds_superseded_record_failed", error=str(e)[:160])


def branches_of(steps: list) -> dict:
    """head branch -> step id, from every spec a step ever ran (current + redone)."""
    out: dict = {}
    try:
        spec_ids: dict = {}
        eids = {s.get("epic_id") for s in steps}
        for s in steps:
            if s.get("spec_id"):
                spec_ids[s["spec_id"]] = int(s["id"])
        for kind, key in (("transient_retry", "failed_spec"), (EV_SUPERSEDED, "spec_id")):
            for ev in _events(eids, kind):
                if ev.get(key):
                    spec_ids.setdefault(ev[key], int(ev.get("epic_spec") or 0))
        if not spec_ids:
            return out
        rows = _db().fetch_all(
            "SELECT t.spec_id, m.pr_branch FROM milestones m JOIN todos t ON t.id = m.todo_id "
            "WHERE t.spec_id = ANY(%s) AND COALESCE(m.pr_branch, '') <> ''", (list(spec_ids),))
        for r in rows or []:
            out[r["pr_branch"]] = spec_ids.get(r["spec_id"])
    except Exception as e:  # noqa: BLE001
        log.info("step_bounds_branches_failed", error=str(e)[:200])
    return out


def _repo_fulls(tenant_id: str, steps: list) -> dict:
    """Squad repo name -> GitHub 'owner/repo' for the project's step repos."""
    out = {}
    try:
        from initiatives import store  # noqa: PLC0415
        names = {(s.get("repo") or "").lower() for s in steps}
        for r in store.tenant_repos(tenant_id):
            if (r.get("name") or "").lower() in names:
                for g in r.get("github") or []:
                    full = str(g).lower().split("github.com/")[-1].strip("/")
                    if full.count("/") == 1:
                        out[r["name"]] = full
                        break
    except Exception as e:  # noqa: BLE001
        log.info("step_bounds_repos_failed", error=str(e)[:200])
    return out


def list_open_prs(tenant_id: str, fulls: Iterable[str], getter=None) -> Optional[list]:
    """Our project's open PRs (GET only). None = unavailable."""
    try:
        from identity.github_token import get_github_token  # noqa: PLC0415
        if getter is None:
            from initiatives.inventory_signals import _gh_get as getter  # noqa: PLC0415
        out = []
        for full in sorted(set(fulls)):
            tok = get_github_token(tenant_id, full) or ""
            if not tok:
                return None
            r = getter(f"https://api.github.com/repos/{full}/pulls", tok,
                       {"state": "open", "per_page": 100})
            if r.status_code != 200:
                return None
            for p in r.json() or []:
                out.append({"number": p.get("number"), "html_url": p.get("html_url"),
                            "user": (p.get("user") or {}).get("login"),
                            "head": (p.get("head") or {}).get("ref"), "repo": full,
                            "title": p.get("title")})
        return out
    except Exception as e:  # noqa: BLE001
        log.info("step_bounds_open_prs_failed", error=str(e)[:200])
        return None


def _close_pr(tenant_id: str, item: dict, comment: str) -> bool:
    """PATCH state=closed + a comment — after re-checking it is OURS and still open."""
    try:
        import httpx  # noqa: PLC0415

        from identity.github_token import get_github_token  # noqa: PLC0415
        full, num = item["repo"], int(item["number"])
        tok = get_github_token(tenant_id, full) or ""
        if not tok:
            return False
        h = {"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json"}
        cur = httpx.get(f"https://api.github.com/repos/{full}/pulls/{num}", headers=h, timeout=15)
        pj = cur.json() if cur.status_code == 200 else {}
        if pj.get("state") != "open" or not is_ours({"user": (pj.get("user") or {}).get("login"),
                                                     "head": (pj.get("head") or {}).get("ref")}):
            return False
        httpx.post(f"https://api.github.com/repos/{full}/issues/{num}/comments", headers=h,
                   json={"body": comment}, timeout=15)
        r = httpx.patch(f"https://api.github.com/repos/{full}/pulls/{num}", headers=h,
                        json={"state": "closed"}, timeout=15)
        return r.status_code < 300
    except Exception as e:  # noqa: BLE001
        log.warning("step_bounds_close_failed", pr=item.get("url"), error=str(e)[:200])
        return False


JANITOR_GAP_S = 1800


def janitor(tenant_id: str, ini: dict, steps: list, *, getter=None, closer=None,
            now: Optional[float] = None) -> dict:
    """18a for an EXECUTING project (throttled): close our superseded PRs, linking the
    replacement. mode 'report' records without closing. Never raises."""
    import time  # noqa: PLC0415
    out: dict = {"closed": [], "would_close": []}
    mode = janitor_mode()
    if mode == "off" or (ini or {}).get("status") != "executing" or not steps:
        return out
    try:
        from initiatives import plan_store  # noqa: PLC0415
        now = time.time() if now is None else now
        eids = {s.get("epic_id") for s in steps if s.get("epic_id")}
        last = _events(eids, EV_JANITOR)
        ts = last[-1].get("_ts") if last else None
        if ts is not None and hasattr(ts, "timestamp") and now - ts.timestamp() < JANITOR_GAP_S:
            return {**out, "throttled": True}
        sup: dict = {}
        dropped: dict = {}
        for ev in _events(eids, EV_SUPERSEDED):
            sup.setdefault(int(ev.get("epic_spec") or 0), []).extend(ev.get("prs") or [])
            if ev.get("replan_dropped"):
                for u in ev.get("prs") or []:
                    dropped.setdefault(int(ev.get("epic_spec") or 0), {})[u] = str(
                        ev.get("why") or "the plan changed")[:200]
        st = [{**s, "_superseded": sup.get(int(s["id"]), []),
               "_replan_dropped": dropped.get(int(s["id"]), {})} for s in steps]
        fulls = _repo_fulls(tenant_id, steps)
        if not fulls:
            return out
        prs = list_open_prs(tenant_id, fulls.values(), getter=getter)
        plan_store.event(min(eids), EV_JANITOR, {"open": len(prs or []), "mode": mode})
        if prs is None:
            return out
        titles = {int(s["id"]): s.get("title") or "" for s in steps}
        for item in supersede_plan(st, prs, branches_of(steps)):
            if mode == "report":
                out["would_close"].append(item["url"])
                continue
            if (closer or _close_pr)(tenant_id, item, close_comment(item, titles.get(
                    item["step"], ""))):
                out["closed"].append(item["url"])
                plan_store.event(min(eids), EV_CLOSED, dict(item))
                log.info("project_zombie_pr_closed", initiative_id=ini.get("id"), pr=item["url"],
                         replacement=item["replacement"])
    except Exception as e:  # noqa: BLE001
        log.warning("step_bounds_janitor_failed", initiative_id=(ini or {}).get("id"),
                    error=str(e)[:300])
    return out


# ── 18b: the goal-end hygiene check ──────────────────────────────────────

def _repo_files(tenant_id: str, full: str, max_bytes: int = 30_000_000) -> Optional[dict]:
    """path -> text of the default branch (tarball GET). None = unavailable / too big."""
    try:
        import httpx  # noqa: PLC0415

        from identity.github_token import get_github_token  # noqa: PLC0415
        tok = get_github_token(tenant_id, full) or ""
        if not tok:
            return None
        r = httpx.get(f"https://api.github.com/repos/{full}/tarball", timeout=60,
                      follow_redirects=True, headers={"Authorization": f"Bearer {tok}"})
        if r.status_code != 200 or len(r.content) > max_bytes:
            return None
        return files_from_tarball(r.content)
    except Exception as e:  # noqa: BLE001
        log.info("step_bounds_tarball_failed", repo=full, error=str(e)[:200])
        return None


RELATED_FETCH_MAX = 25


def related_prs(tenant_id: str, ini: dict, steps: list, prs: list, branch_of: dict,
                goal_files: set, fetch) -> dict:
    """url -> why, for our open PRs no step links: one of the PROJECT's own specs
    opened it, or it changes a file this goal's merged PRs changed. Never raises."""
    out: dict = {}
    try:
        from initiatives import pr_triage  # noqa: PLC0415
        linked = {u for s in steps for u in s.get("pr_urls") or []}
        cand = [p for p in prs if is_ours(p) and p.get("html_url") not in linked
                and p.get("head") not in (branch_of or {})]
        own = pr_triage.project_urls(tenant_id, ini["id"]) if cand else set()
        for p in cand[:RELATED_FETCH_MAX]:
            u = p["html_url"]
            if u in own:
                out[u] = "a PR of this project, not linked to a live step"
                continue
            full = str(p.get("repo") or "").lower()
            hit = sorted(f["filename"] for f in fetch(u) or []
                         if (full, f.get("filename")) in goal_files)
            if hit:
                out[u] = "it changes the goal's files (" + ", ".join(hit[:2])[:120] + ")"
    except Exception as e:  # noqa: BLE001
        log.info("step_bounds_related_failed", initiative_id=(ini or {}).get("id"),
                 error=str(e)[:200])
    return out


async def goal_hygiene(tenant_id: str, ini: dict, m: dict, ms: list, *, fetch=None) -> dict:
    """18b at goal end. {report, verdict} — {} when disabled / unavailable. Never raises."""
    try:
        import asyncio  # noqa: PLC0415

        from initiatives import constraints, dead_review, store  # noqa: PLC0415
        steps = [s for x in ms for s in x.get("specs") or []]
        fulls = _repo_fulls(tenant_id, steps)
        prs = await asyncio.to_thread(list_open_prs, tenant_id, fulls.values())
        fetch = fetch or (lambda u: constraints.pr_changes(tenant_id, u))
        added: dict = {}
        goal_files: set = set()
        mine = {int(s["id"]) for s in m.get("specs") or []}
        deletes = []
        for s in steps:
            for u in s.get("pr_urls") or []:
                ch = await asyncio.to_thread(fetch, u) or []
                full = u.split("github.com/")[-1].rsplit("/pull/", 1)[0].lower()
                added.setdefault(full, []).extend(f["filename"] for f in ch
                                                  if f.get("status") == "added")
                if int(s["id"]) in mine and s.get("status") == "merged":
                    goal_files |= {(full, f["filename"]) for f in ch if f.get("filename")}
            if "delete" in bounds_for(s)["kinds"] and s.get("status") == "merged":
                chk = [ev for ev in _events([s.get("epic_id")], EV_CHECKED)
                       if int(ev.get("epic_spec") or 0) == int(s["id"])]
                bad = any(v.get("check") == "delete" for ev in chk
                          for v in ev.get("violations") or [])
                deletes.append({"id": int(s["id"]), "title": s.get("title"),
                                "verified": bool(chk) and not bad})
        files = {}
        for full in fulls.values():
            got = await asyncio.to_thread(_repo_files, tenant_id, full)
            if got is not None:
                files[full] = got
        names = [r.get("name") or "" for r in store.tenant_repos(tenant_id)]
        bo = await asyncio.to_thread(branches_of, steps)
        related = await asyncio.to_thread(related_prs, tenant_id, ini, steps, prs or [], bo,
                                          goal_files, fetch)
        rep = hygiene_report(steps, prs or [], bo, files, added,
                             system_aliases(names, own=fulls.keys()), deletes, related,
                             dead_review.kept_dead(steps + [{"epic_id": m.get("epic_id")}]))
        rep["unavailable"] = prs is None
        return {"report": rep, "verdict": hygiene_verdict(rep)}
    except Exception as e:  # noqa: BLE001
        log.warning("step_bounds_hygiene_failed", initiative_id=ini.get("id"), error=str(e)[:300])
        return {}
