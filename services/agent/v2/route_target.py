"""v2/route_target.py — route-ask-unregistered (routefix, owner 2026-11-10).

Forensic out/forensic-wrong-repo-mcp-2026-11-10.md (S-Q45HCN): «add a create-group
feature in the mcp» — no registered project is "mcp", discovery said so (self-check
25/72, one question "what do you mean by mcp?"), yet every layer removed the doubt
and PR #53 landed on Super Agent. This module holds the generic fix for every tenant:

1. A request that NAMES a system no registered project has (a discovery inventory
   row status=missing with no project, whose term sits in the user's own words as
   the place of the change: "in the mcp", «في ال mcp») AND discovery doubted it
   (its own last confidence check was below the threshold, or its question names
   the term) → ONE question with buttons: the closest projects, "Connect <repo>"
   for installed-but-unregistered repos, or type another. Not counted against the
   ≥2-question rule / the conversation budget; asked at most once per request.
2. An explicit project name / repo / alias in the request wins: it pins the
   affected projects (discovery may only add) and the target is "confirmed".
3. (report_validator) confidence = min(self-check, empirical) when the agent
   emitted below its threshold; both are logged.
4. The spec-gen affected-projects hint says "confirmed" only when it is; otherwise
   "best guess — must be confirmed".
5. No model-shopping past an open target question: spec_gen halts on low
   confidence and the question is asked instead (brain ambiguity gate).
6. The plan card names the target ("🎯 Will change: <Project> (<org/repo>)") and,
   when guessed, says "I couldn't find X …; I'm assuming Y" with
   [That's right] / [Choose another project].
7. (coverage_graph) a target-level missing system can't be "covered" by a todo in
   a guessed project.

Default ON (owner rule: new flags default on); "off" in the flag store = rollback
(env > feature_flags > default). Every entry point is fail-open: on any error the
pipeline behaves exactly as before.
"""
from __future__ import annotations

import re
from contextvars import ContextVar
from typing import Any, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.route_target")

_OFF = ("off", "0", "false", "no", "shadow")
DEFAULT_THRESHOLD = 72

# The answer to a target question, for the discovery run that follows it in the
# same request (so the question is never asked twice for one request).
_ANSWERED: ContextVar[Optional[dict]] = ContextVar("sq_route_answered", default=None)
# Set while spec_gen runs for a request whose target question is still open
# (status "guess", never asked): the brain gate halts instead of walking the chain.
_SPEC_ASK_OPEN: ContextVar[bool] = ContextVar("sq_route_spec_ask_open", default=False)

KEYCAPS = ("1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣")
CHOOSE_EMOJI = "\U0001f4cb"  # 📋 — "Choose another project" on the plan card
MAX_OPTIONS = 5
# An explicit name pins the target only in a request a person typed: a long text
# (step briefs, pasted logs) or one naming many projects lists them as context.
NAMED_MAX_CHARS = 1200
NAMED_MAX_PROJECTS = 2


def enabled(tenant_id: str = "") -> bool:
    return True


# ── names: projects, repos, aliases ──────────────────────────────────────

# Words too generic to name a project on their own ("Website" was an enum value in
# S-4EGF95, "landing" a funnel step in S-EHFWMT / S-FJJ43S).
_GENERIC = frozenset({
    "website", "web", "site", "backend", "frontend", "front", "back", "end", "api",
    "app", "apps", "application", "panel", "admin", "dashboard", "portal", "mobile",
    "service", "services", "servicee", "server", "client", "core", "landing", "page",
    "main", "platform", "system", "new", "old", "test", "docs", "the", "management",
    "customer", "customers", "student", "students", "course", "courses", "b2b", "b2c",
    "v1", "v2", "v3", "ui", "ai", "agent", "bot", "store", "shop", "crm", "lms", "cms",
})
_CUE = r"(?:project|repo|repository|codebase|مشروع|ريبو|المشروع)"


def _norm(s: Any) -> str:
    s = re.sub(r"[\-_/.:,;!?()\[\]{}\"'«»`*]+", " ", str(s or "").lower())
    return re.sub(r"\s+", " ", s).strip()


def repo_fulls(project: Optional[dict]) -> list[str]:
    """'Owner/name' repos of a project (repos values: 'o/r' or {'url': 'o/r'})."""
    out: list[str] = []
    repos = (project or {}).get("repos") or {}
    if isinstance(repos, dict):
        for v in repos.values():
            if isinstance(v, dict):
                v = v.get("full_name") or v.get("url") or v.get("github") or ""
            v = re.sub(r"^(https?://)?(www\.)?github\.com/", "", str(v or "").strip(), flags=re.I)
            v = re.sub(r"\.git$", "", v.strip("/"))
            if v.count("/") == 1 and v not in out:
                out.append(v)
    return out


def _aliases(project: dict) -> list[str]:
    p = project or {}
    out = [str(p.get("name") or "")]
    repos = p.get("repos") or {}
    if isinstance(repos, dict):
        out += [str(k) for k in repos]
    out += [f.split("/", 1)[1] for f in repo_fulls(p)]
    settings = p.get("settings") if isinstance(p.get("settings"), dict) else {}
    for v in (p.get("aliases"), settings.get("aliases")):
        if isinstance(v, str):
            out.append(v)
        elif isinstance(v, list):
            out += [str(x) for x in v]
    seen: set = set()
    res: list[str] = []
    for a in out:
        n = _norm(a)
        if len(n) >= 3 and n not in seen:
            seen.add(n)
            res.append(n)
    return res


def named_projects(text: str, projects: Optional[dict]) -> list[str]:
    """Project ids the request names explicitly (name, repo, repo alias, 'Owner/repo').
    A name made only of generic words ("Backend v1", "Panel") counts only next to a
    cue word ("the project Backend v1", "Panel repo"). Pure, deterministic."""
    raw = str(text or "").lower()
    if len(raw) > NAMED_MAX_CHARS:   # a composed brief / pasted log lists projects as CONTEXT
        return []
    t = f" {_norm(text)} "
    hits: list[str] = []
    for pid, p in (projects or {}).items():
        if not isinstance(p, dict):
            continue
        if any(f.lower() in raw for f in repo_fulls(p)):
            hits.append(pid)
            continue
        for a in _aliases(p):
            esc = re.escape(a)
            if all(tok in _GENERIC or tok.isdigit() for tok in a.split()):
                pat = rf"(?:{_CUE}\s+(?:the\s+)?{esc}(?![a-z0-9])|(?<![a-z0-9]){esc}\s+{_CUE})"
            else:
                pat = rf"(?<![a-z0-9]){esc}(?![a-z0-9])"
            if re.search(pat, t):
                hits.append(pid)
                break
    return hits if len(hits) <= NAMED_MAX_PROJECTS else []


def mentioned_projects(text: str, projects: Optional[dict]) -> list[str]:
    """Project ids a request of ANY length mentions by a specific name / repo (generic-word names never count
    alone). Unlike named_projects() no length / count cap: used only to NARROW discovery's affected set, never to
    add a project (pytest #14853 run 2: a 2.2 kB request about pytest planned a step for the unrelated sandbox
    project). Pure."""
    raw = str(text or "").lower()
    t = f" {_norm(text)} "
    hits: list[str] = []
    for pid, p in (projects or {}).items():
        if not isinstance(p, dict):
            continue
        if any(f.lower() in raw for f in repo_fulls(p)):
            hits.append(pid)
            continue
        for a in _aliases(p):
            if all(tok in _GENERIC or tok.isdigit() for tok in a.split()):
                continue
            if re.search(rf"(?<![a-z0-9]){re.escape(a)}(?![a-z0-9])", t):
                hits.append(pid)
                break
    return hits


def scope_to_request(affected: list, named: list, mentioned: list) -> tuple[list, list]:
    """PURE. (kept, dropped): discovery's affected projects restricted to the ones the request names / mentions;
    unchanged when the request mentions none of them (nothing to anchor on)."""
    anchor = set(named) | set(mentioned)
    kept = [a for a in affected if a in anchor]
    if not anchor or not kept:
        return list(affected), []
    return sorted(set(kept) | set(named)), [a for a in affected if a not in anchor]


def _alias_tokens(projects: Optional[dict]) -> set:
    out: set = set()
    for p in (projects or {}).values():
        if isinstance(p, dict):
            for a in _aliases(p):
                out.add(a)
                out.update(a.split())
    return out


# ── the unregistered named target ────────────────────────────────────────

_STOP = frozenset({
    "system", "systems", "module", "modules", "service", "services", "feature", "features",
    "tool", "tools", "the", "a", "an", "new", "existing", "capability", "component", "page",
    "screen", "app", "api", "endpoint", "endpoints", "ui", "for", "of", "in", "and", "or", "to",
    "with", "where", "would", "live", "could", "be", "is", "it", "that", "this", "on", "by",
    "generation", "table", "tables", "data", "create", "creation", "add", "logic", "flow",
    "style", "registry", "group", "groups", "user", "users", "from", "into", "inside",
    "support", "integration", "layer", "code", "repo", "project", "name", "type",
})
_TERM_RE = re.compile(r"[A-Za-z][A-Za-z0-9_\-]{1,30}")
_AR_LOC = r"(?:في|فى|داخل|ضمن|على|جوا|جوه)"
# The row is about a whole SYSTEM (where the feature would live), not a feature
# inside a project — or discovery's note says it found the term nowhere.
_SYSTEM_RE = re.compile(r"\b(?:system|module|service|server|app|application|platform|repo|repository|"
                        r"project|integration|product|backend|frontend)\b|نظام|خدمة|تطبيق|مشروع", re.I)
_NOWHERE_RE = re.compile(r"(?:across|in)\s+(?:all|any|every|each)\b.{0,40}\b(?:projects?|repos?|repositories)\b|"
                         r"nothing real|no real match|found nothing|not (?:found|present) in any|"
                         r"doesn.?t exist in any|none of the .{0,30}(?:projects?|repos?)|no (?:connected )?project (?:has|is)|"
                         r"في (?:كل|أي) المشاريع|ما لقيت|لم أجد", re.I)


def _names_a_system(item: dict, term: str) -> bool:
    notes = str(item.get("notes") or "")
    nowhere = bool(_NOWHERE_RE.search(notes)) and term in notes.lower()
    return nowhere or bool(_SYSTEM_RE.search(str(item.get("component") or "")))


def _terms(item: dict) -> list[str]:
    seen: set = set()
    res: list[str] = []
    for m in _TERM_RE.finditer(str(item.get("component") or "")):
        x = m.group(0).lower()
        if "_" in x:   # a code identifier (a table / class), not a system the user named
            continue
        if x not in _STOP and x not in seen:
            seen.add(x)
            res.append(x)
    return res


def _word(term: str) -> str:
    """A standalone word — not part of an identifier, path or URL
    (b2b_def_course, /courses/, v1-api)."""
    return rf"(?<![\w/\-.@]){re.escape(term)}(?![\w/\-@]|\.\w)"


def _is_place_of_change(text: str, term: str) -> bool:
    """The term is where the user wants the change: "in the mcp", «في ال mcp»,
    "the mcp server", «نظام ال mcp». Pure."""
    t = str(text or "").lower()
    e = re.escape(term)
    end = r"(?![\w/\-@]|\.\w)"
    pats = (
        rf"\b(?:in|inside|into|within)\s+(?:the\s+|our\s+|my\s+)?{e}{end}",
        rf"{_AR_LOC}\s*(?:ال)?\s*{e}{end}",
        rf"(?:^|\s)(?:بال|بـ)\s*{e}{end}",
        rf"(?<![\w/\-.@]){e}\s+(?:server|system|app|repo|project|module|service)\b",
        rf"(?:نظام|خدمة|سيرفر|تطبيق|مشروع)\s*(?:ال)?\s*{e}{end}",
    )
    return any(re.search(p, t) for p in pats)


def unregistered_target(text: str, inventory: Optional[list], projects: Optional[dict], *,
                        self_check: Optional[int] = None,
                        threshold: int = DEFAULT_THRESHOLD,
                        questions: Optional[list] = None,
                        glossary: Optional[set] = None) -> Optional[dict]:
    """The request's named system that no registered project has, or None. Pure.

    Needs ALL of: an inventory row 'missing' with no project that is about a whole
    system (or whose note says the term was found nowhere); one of its terms in the
    user's own words as the place of the change; the term matches no project name /
    repo / alias / glossary term; and discovery doubted the target (its own last
    confidence check < threshold, or one of its questions names the term).
    7-day replay (105 specs): only S-Q45HCN qualifies, also with every self-check low."""
    raw = str(text or "").lower()
    known = _alias_tokens(projects) | {str(g).lower() for g in (glossary or ())}
    qtext = " ".join(str(q or "") for q in (questions or [])).lower()
    low = self_check is not None and int(self_check) < int(threshold)
    for item in inventory or []:
        if not isinstance(item, dict) or item.get("status") != "missing":
            continue
        if str(item.get("project_id") or "").strip():
            continue
        for term in _terms(item):
            if not re.search(_word(term), raw) or term in known:
                continue
            if not _is_place_of_change(text, term) or not _names_a_system(item, term):
                continue
            asked = bool(re.search(_word(term), qtext))
            if not (low or asked):
                continue
            return {"term": term, "inv_id": str(item.get("id") or ""),
                    "component": str(item.get("component") or "")[:160],
                    "reason": "+".join(r for r, on in (("self_check", low), ("question", asked)) if on)}
    return None


# ── options for the one question ─────────────────────────────────────────

def closest_projects(assumed: Optional[list], projects: Optional[dict], hint_text: str = "",
                     k: int = 3) -> list[str]:
    """The guessed projects first, then projects named in discovery's own text."""
    projects = projects or {}
    out = [p for p in (assumed or []) if p in projects][:k]
    for pid in named_projects(hint_text, projects):
        if len(out) >= k:
            break
        if pid not in out:
            out.append(pid)
    return out


async def unregistered_repos(tenant_id: str, projects: Optional[dict], term: str = "",
                             k: int = 2) -> list[str]:
    """Repos the tenant's own GitHub App installations see that no project has
    (term-matching first, then the newest). [] on any failure (fail-open)."""
    import asyncio  # noqa: PLC0415
    try:
        from initiatives import greenfield  # noqa: PLC0415
        connected = {f.lower() for p in (projects or {}).values() if isinstance(p, dict)
                     for f in repo_fulls(p)}
        repos: list[dict] = []
        for inst in greenfield.installations(tenant_id)[:3]:
            repos += await asyncio.wait_for(greenfield._installation_repos(inst, cap_pages=2), 12)
    except Exception as e:  # noqa: BLE001
        _log.info("route_target.installation_repos_failed", error=str(e)[:160])
        return []
    free = [r for r in repos if r.get("full_name") and str(r["full_name"]).lower() not in connected]
    t = (term or "").lower()
    match = [r for r in free if t and t in str(r.get("name") or "").lower()]
    rest = sorted([r for r in free if r not in match],
                  key=lambda r: str(r.get("created_at") or ""), reverse=True)
    return [str(r["full_name"]) for r in (match + rest)][:max(0, k)]


def build_options(pids: list, repos: list, projects: Optional[dict]) -> list[dict]:
    opts: list[dict] = []
    for pid in pids:
        p = (projects or {}).get(pid) or {}
        opts.append({"kind": "project", "pid": pid, "name": str(p.get("name") or pid),
                     "repo": (repo_fulls(p) or [""])[0]})
    for full in repos:
        opts.append({"kind": "connect", "repo": full, "name": full.split("/", 1)[-1]})
    opts = opts[:MAX_OPTIONS]
    for i, o in enumerate(opts):
        o["key"] = KEYCAPS[i]
    return opts


def question_text(term: str, options: list, found: bool = False) -> str:
    """English; shared.wa_send renders it once in the request's language. The keycap
    lines at the tail become buttons (slack_formatter CHOICE_BUTTONS)."""
    if found and term:
        head = f"🎯 \"{term}\" appears in more than one of your projects. "
    elif term:
        head = f"🎯 I couldn't find \"{term}\" in your connected projects. "
    else:
        head = "🎯 Let's make sure I change the right project. "
    lines = [head + "Which project should this change go in?",
             "Tap one, or type another project or repo name.", ""]
    for o in options:
        label = o["name"] if o["kind"] == "project" else f"Connect {o['name']}"
        lines.append(f"{o['key']} {label}")
    return "\n".join(lines)


def map_answer(text: str, options: Optional[list]) -> Optional[dict]:
    """The option a reply picks (keycap, its number, or the exact name), else None."""
    s = str(text or "").strip()
    options = options or []
    if not s:
        return None
    for o in options:
        if o.get("key") and s.startswith(o["key"]):
            return o
    m = re.fullmatch(r"\s*([1-9])\s*[.)]?\s*", s)
    if m and int(m.group(1)) <= len(options):
        return options[int(m.group(1)) - 1]
    n = _norm(s)
    for o in options:
        if n in {_norm(o.get("name")), _norm(o.get("repo")), _norm(f"connect {o.get('name')}")}:
            return o
    return None


# ── asking (orchestrator glue) ───────────────────────────────────────────

async def ask(orch: Any, *, phone: str, channel: str, chat_id: str, tenant_id: str,
              workspace_id: str, original_text: str, term: str, options: list,
              origin_sid: str = "", found: bool = False) -> bool:
    """Open ONE clarification (outside the ≥2 rule and the conversation budget —
    asked at most once per request) and send the question with buttons."""
    if not options:
        return False
    if __import__("v2.thread_followup", fromlist=["_"]).current():  # thread follow-up: parent is context
        return False
    from clarification import state as _cs  # noqa: PLC0415
    from v2 import action_buttons as _sf  # noqa: PLC0415
    from v2.orchestration import session_manager as _sm  # noqa: PLC0415
    msg = question_text(term, options, found=found)
    clar = _cs.open_clarification(
        phone=phone, tenant_id=tenant_id, workspace_id=workspace_id, channel=channel,
        chat_id=chat_id, original_text=original_text, questions=[msg.splitlines()[0]],
        confidence=0.0)
    if not clar:
        return False
    _sm.update(clar, data={"route_question": {"term": term, "options": options,
                                              "origin_sid": origin_sid}})
    tok = _sf.CHOICE_BUTTONS.set(True)
    try:
        await orch.wa_send(phone, msg, channel, chat_id)
    finally:
        _sf.CHOICE_BUTTONS.reset(tok)
    _log.info("route_target.question_asked", clar_sid=clar[:16], term=term, origin=origin_sid[:12],
              options=[o["kind"] + ":" + (o.get("pid") or o.get("repo") or "") for o in options])
    return True


def _close_origin(sid: str, reason: str) -> None:
    from v2 import request_scope as _rscope  # noqa: PLC0415
    from v2.orchestration import session_manager as _sm  # noqa: PLC0415
    _sm.close(sid, "cancelled")
    _rscope.cancel_open_specs(sid, reason)


def _session_data(session: Optional[dict]) -> dict:
    import json  # noqa: PLC0415
    d = (session or {}).get("data") or {}
    if isinstance(d, str):
        try:
            d = json.loads(d)
        except ValueError as e:
            _log.debug("route_target.bad_session_data", error=str(e)[:80])
            d = {}
    return d if isinstance(d, dict) else {}


def _glossary_terms(workspace_id: str) -> set:
    if not workspace_id:
        return set()
    try:
        import db as _db  # noqa: PLC0415
        with _db.get_cursor() as cur:
            cur.execute("SELECT lower(name) AS n FROM project_atlas WHERE workspace_id = %s "
                        "AND kind = 'business_term' LIMIT 2000", (workspace_id,))
            return {str(r["n"]) for r in (cur.fetchall() or []) if r.get("n")}
    except Exception as e:  # noqa: BLE001 — the glossary is a soft signal
        _log.debug("route_target.glossary_failed", error=str(e)[:120])
        return set()


async def after_discovery(orch: Any, *, sid: str, report: Any, text: str, projects: dict,
                          phone: str, channel: str, chat_id: str, tenant_id: str,
                          workspace_id: str) -> bool:
    """Right after discovery persisted its report: persist discovery_route (+ the
    pinned affected ids, + the target-level inventory flag) and ask the one target
    question when needed. True = parked on that question."""
    if not enabled(tenant_id):
        return False
    try:
        return await _after_discovery(orch, sid=sid, report=report, text=text, projects=projects,
                                      phone=phone, channel=channel, chat_id=chat_id,
                                      tenant_id=tenant_id, workspace_id=workspace_id)
    except Exception as e:  # noqa: BLE001 — fail-open: behave as before
        _log.warning("route_target.after_discovery_failed", sid=sid[:12], error=str(e)[:200])
        return False


def decide(*, text: str, report: Any, data: dict, projects: dict, answered: Optional[dict],
           glossary: Optional[set] = None, term_owners: Optional[dict] = None) -> tuple[dict, dict]:
    """(route, session-data update) for a finished discovery. Pure — the replay
    tests drive exactly this with the stored records."""
    projects = projects or {}
    named = named_projects(text, projects)
    affected = sorted(getattr(report, "affected_project_ids", None) or data.get("discovery_affected_project_ids") or [])
    inventory = list(data.get("discovery_component_inventory") or [])
    tgt = None if named else unregistered_target(
        text, inventory, projects, self_check=getattr(report, "self_check_confidence", None),
        threshold=int(getattr(report, "self_check_threshold", None) or DEFAULT_THRESHOLD),
        questions=data.get("discovery_questions") or [], glossary=glossary)
    route: dict = {"v": 1, "named_pids": named, "assumed_pids": affected,
                   "self_check": getattr(report, "self_check_confidence", None),
                   "empirical": getattr(report, "empirical_confidence", None),
                   "confidence": round(float(getattr(report, "confidence", 0.0) or 0.0), 2)}
    hits = {p: int(c) for p, c in ((term_owners or {}).get(tgt["term"]) or {}).items()
            if p in projects and int(c or 0) > 0} if tgt else {}
    from v2.agents.discovery.retrieval import term_owner  # noqa: PLC0415
    owner = term_owner(hits) if hits else ""
    upd: dict = {}
    if named:
        route["status"] = "named"
    elif answered and answered.get("pid"):
        route.update(status="answered", answered_pid=answered["pid"])
    elif tgt and owner:
        # The index says the named system lives in a REGISTERED project (S-Q45HCN: "mcp" →
        # B2b Servicee, 95 of 99 hits) — route there; a guessed project with no hit drops out.
        route.update(tgt)
        route.update(status="indexed", indexed_pid=owner, hits=hits)
        upd["discovery_affected_project_ids"] = [owner] + [a for a in affected if a != owner and hits.get(a)]
        if inventory:
            upd["discovery_component_inventory"] = [
                {**c, "project_id": owner, "located_by_index": owner}
                if isinstance(c, dict) and c.get("id") == tgt["inv_id"] else c for c in inventory]
    elif tgt:
        route.update(tgt)
        route.update(status="guess", asked=bool(answered))
        if hits:   # in the index, but in several projects → ask among THEM
            route.update(reason="index_ambiguous",
                         hit_pids=[p for p, _c in sorted(hits.items(), key=lambda kv: -kv[1])][:3])
    else:
        route["status"] = "clear"
    upd["discovery_route"] = route
    kept, dropped = scope_to_request(affected, named, mentioned_projects(text, projects)) if affected else ([], [])
    if dropped:   # a project the request never mentions is not part of it (a broken repo there is an ops incident)
        upd["discovery_affected_project_ids"] = kept
        route["scoped_out_pids"] = dropped
        _log.info("route_target.scoped_to_request", kept=kept, dropped=dropped)
    elif named and affected and set(named) - set(affected):   # discovery may only ADD to the named ones
        upd["discovery_affected_project_ids"] = sorted(set(named) | set(affected))
    if route["status"] == "guess" and tgt and inventory:
        upd["discovery_component_inventory"] = [
            {**c, "target_unregistered": True}
            if isinstance(c, dict) and c.get("id") == tgt["inv_id"] else c for c in inventory]
    return route, upd


async def _after_discovery(orch: Any, *, sid: str, report: Any, text: str, projects: dict,
                           phone: str, channel: str, chat_id: str, tenant_id: str,
                           workspace_id: str) -> bool:
    from v2.orchestration import session_manager as _sm  # noqa: PLC0415
    data = _session_data(_sm.get_session_by_id(sid))
    glossary = _glossary_terms(workspace_id)
    pre = unregistered_target(
        text, list(data.get("discovery_component_inventory") or []), projects,
        self_check=getattr(report, "self_check_confidence", None),
        threshold=int(getattr(report, "self_check_threshold", None) or DEFAULT_THRESHOLD),
        questions=data.get("discovery_questions") or [], glossary=glossary)
    owners = {}
    if pre:   # discovery says "not found" — ask the index (names + paths, every project)
        from v2.agents.discovery.retrieval import term_hits  # noqa: PLC0415
        owners = {pre["term"]: term_hits(tenant_id, workspace_id, pre["term"])}
    route, upd = decide(text=text, report=report, data=data, projects=projects,
                        answered=_ANSWERED.get(), glossary=glossary, term_owners=owners)
    _sm.update(sid, data=upd)
    _log.info("route_target.after_discovery", sid=sid[:12], status=route["status"],
              term=route.get("term", ""), reason=route.get("reason", ""),
              indexed=route.get("indexed_pid", ""), hits=route.get("hits") or {},
              named=route["named_pids"], assumed=route["assumed_pids"],
              self_check=route["self_check"], empirical=route["empirical"],
              confidence=route["confidence"])
    if route["status"] != "guess" or route.get("asked"):
        return False
    hint = " ".join([str(data.get("discovery_summary") or "")]
                    + [str(q) for q in data.get("discovery_questions") or []])
    pids = list(route.get("hit_pids") or []) or closest_projects(route["assumed_pids"], projects, hint)
    repos = [] if route.get("hit_pids") else await unregistered_repos(
        tenant_id, projects, route["term"], k=max(1, MAX_OPTIONS - len(pids)))
    from v2 import request_scope as _rscope  # noqa: PLC0415
    options = build_options(pids, repos, projects)
    ok = await ask(orch, phone=phone, channel=channel, chat_id=chat_id, tenant_id=tenant_id,
                   workspace_id=workspace_id, original_text=_rscope.with_followups(sid, text),
                   term=route["term"], options=options, origin_sid=sid,
                   found=bool(route.get("hit_pids")))
    if ok:
        _sm.update(sid, data={"discovery_route": {**route, "asked": True}})
        _close_origin(sid, "superseded_by_route_question")
    elif not options or __import__("v2.thread_followup", fromlist=["_"]).current():
        # Not askable here (a thread follow-up's parent is the context / nothing to offer):
        # proceed as before — the plan card still says it's a guess, with [Choose another project].
        _sm.update(sid, data={"discovery_route": {**route, "asked": True, "unaskable": True}})
        _log.info("route_target.ask_skipped", sid=sid[:12], term=route["term"], options=len(options))
    return ok


async def ask_if_open(orch: Any, sid: str, text: str, phone: str, channel: str, chat_id: str,
                      tenant_id: str, workspace_id: str) -> bool:
    """spec_gen halted on low confidence while the target question is still open
    (point 5): ask it instead of walking to another model. True = asked."""
    if not enabled(tenant_id):
        return False
    try:
        from v2.orchestration import session_manager as _sm  # noqa: PLC0415
        route = _session_data(_sm.get_session_by_id(sid)).get("discovery_route") or {}
        if route.get("status") != "guess" or route.get("asked"):
            return False
        projects = orch._get_user_projects(phone, tenant_id) or {}
        pids = closest_projects(route.get("assumed_pids") or [], projects)
        repos = await unregistered_repos(tenant_id, projects, route.get("term", ""),
                                         k=max(1, MAX_OPTIONS - len(pids)))
        ok = await ask(orch, phone=phone, channel=channel, chat_id=chat_id, tenant_id=tenant_id,
                       workspace_id=workspace_id, original_text=text, term=route.get("term", ""),
                       options=build_options(pids, repos, projects), origin_sid=sid)
        if ok:
            _sm.update(sid, data={"discovery_route": {**route, "asked": True}})
            from v2 import request_scope as _rscope  # noqa: PLC0415
            _rscope.cancel_open_specs(sid, "superseded_by_route_question")
        return ok
    except Exception as e:  # noqa: BLE001
        _log.warning("route_target.ask_if_open_failed", sid=sid[:12], error=str(e)[:200])
        return False


def _clarified(data: dict, question: str, answer: str) -> str:
    original = str(data.get("original_text") or "").strip()
    return f"{original}\n\n— {question}\n  → {answer}" if original else answer


async def on_answer(pending: Optional[dict], text: str, tenant_id: str = "") -> Optional[tuple]:
    """A reply to an open target question. None = not a target question (the normal
    clarification flow runs). ("reply", msg) = answer the user and stop;
    ("proceed", clarified_text) = continue as a fresh request."""
    data = _session_data(pending)
    rq = data.get("route_question")
    if not pending or not isinstance(rq, dict) or not enabled(tenant_id):
        return None
    try:
        from v2.orchestration.text_intents import is_cancel_intent  # noqa: PLC0415
        if is_cancel_intent(text):
            return None
    except Exception as e:  # noqa: BLE001
        _log.debug("route_target.cancel_check_failed", error=str(e)[:120])
    from clarification import state as _cs  # noqa: PLC0415
    opt = map_answer(text, rq.get("options") or [])
    if opt and opt.get("kind") == "connect":
        _cs.abandon(pending["id"], "route_connect_repo")
        _log.info("route_target.answer", clar_sid=pending["id"][:16], kind="connect", repo=opt["repo"])
        return ("reply", f"🔗 {opt['repo']} isn't connected to Squad yet, so I can't change it. "
                         f"Connect it as a project first (Projects → Add project → {opt['repo']}), "
                         "then send your request again. Nothing was started.")
    if opt:
        answer = f"The change goes in the project \"{opt['name']}\""
        answer += f" ({opt['repo']})." if opt.get("repo") else "."
    else:
        answer = str(text or "").strip()
    hist = data.get("clarification_history") or []
    question = str(((hist[-1] or {}).get("questions") or [""])[0]) if hist else ""
    _cs.record_answer_and_advance(session=pending, answer=answer, next_questions=None, new_confidence=1.0)
    __import__("v2.thread_followup", fromlist=["_"]).mark_cleared(pending)
    from v2 import request_anchor as _ra  # noqa: PLC0415
    _ra.inherit_from(pending)
    _cs.transition_to_spec_gen(pending["id"])
    _ANSWERED.set({"term": rq.get("term", ""), "pid": (opt or {}).get("pid", ""),
                   "kind": (opt or {}).get("kind", "other")})
    _log.info("route_target.answer", clar_sid=pending["id"][:16], kind=(opt or {}).get("kind", "other"),
              pid=(opt or {}).get("pid", ""))
    return ("proceed", _clarified(data, question, answer))


def _is_choose_another(text: str) -> bool:
    s = str(text or "").strip()
    return s.startswith(CHOOSE_EMOJI) or _norm(s) in (
        "choose another project", "another project", "change project", "wrong project")


async def on_route_session(orch: Any, session: dict, text: str, tenant_id: str,
                           channel: str, chat_id: str) -> Optional[str]:
    """Top of _route_session (via session_ux): [Choose another project] on a plan
    card, or a button click aimed at the target question itself. None = not ours."""
    if not enabled(tenant_id):
        return None
    state = session.get("state") or ""
    data = _session_data(session)
    phone = session.get("phone", "") or ""
    if state == "awaiting_clarification" and isinstance(data.get("route_question"), dict):
        r = await on_answer(session, text, tenant_id)
        if r is None:
            return None
        if r[0] == "reply":
            return r[1]
        return await orch._handle_new_message(phone, r[1], channel, chat_id, tenant_id,
                                              session.get("workspace_id", "") or "")
    route = data.get("discovery_route")
    if state != "spec_pending_approval" or not isinstance(route, dict) or not _is_choose_another(text):
        return None
    projects = orch._get_user_projects(phone, tenant_id) or {}
    current = ([route["answered_pid"]] if route.get("answered_pid") else []) \
        or list(route.get("named_pids") or []) or list(route.get("assumed_pids") or [])
    pids = (current + [p for p in projects if p not in current])[:MAX_OPTIONS - 1]
    repos = await unregistered_repos(tenant_id, projects, route.get("term", ""),
                                     k=max(1, MAX_OPTIONS - len(pids)))
    from v2.orchestration.session_ux import first_user_text  # noqa: PLC0415
    ok = await ask(orch, phone=phone, channel=channel, chat_id=chat_id, tenant_id=tenant_id,
                   workspace_id=session.get("workspace_id", "") or "",
                   original_text=first_user_text(session) or "", term=route.get("term", ""),
                   options=build_options(pids, repos, projects), origin_sid=session["id"])
    if not ok:
        return None
    _close_origin(session["id"], "route_choose_another")
    return ""


# ── spec_gen: the affected-projects hint + no model-shopping (points 4, 5) ─

def _confirmed(discovery: dict, threshold: int = DEFAULT_THRESHOLD) -> bool:
    route = discovery.get("discovery_route")
    route = route if isinstance(route, dict) else {}
    if route.get("status") in ("named", "answered", "indexed"):
        return True
    if route.get("status") == "guess":
        return False
    if "discovery_confidence" not in discovery:   # no measured confidence → legacy wording
        return True
    try:
        conf = float(discovery.get("discovery_confidence") or 0.0)
    except (TypeError, ValueError) as e:
        _log.debug("route_target.bad_confidence", error=str(e)[:80])
        conf = 0.0
    return conf >= threshold / 100.0


def _owner_card() -> bool:
    try:
        from v2 import plan_card_owner as _pco  # noqa: PLC0415
        return _pco.on()
    except Exception as e:  # noqa: BLE001
        _log.debug("route_target.owner_card_flag_failed", error=type(e).__name__)
        return False


def affected_projects_hint(discovery: Optional[dict], projects: Optional[list]) -> str:
    """The spec-gen affected-projects block (C8, was spec_generator's body). Says
    "AUTHORITATIVE / confirmed" only when it really is (point 4); also arms the
    point-5 halt for this spec_gen run (_SPEC_ASK_OPEN)."""
    on = enabled()
    route = discovery.get("discovery_route") if isinstance(discovery, dict) else None
    _SPEC_ASK_OPEN.set(bool(on and isinstance(route, dict) and route.get("status") == "guess"
                            and not route.get("asked")))
    if not isinstance(discovery, dict) or not discovery:
        return ""
    affected = [str(p).strip() for p in (discovery.get("discovery_affected_project_ids") or [])
                if str(p).strip()]
    if not affected:
        return ""
    name_by_pid = {str(p["id"]): str(p.get("name") or p["id"]) for p in (projects or [])
                   if isinstance(p, dict) and p.get("id")}
    confirmed = (not on) or _confirmed(discovery)
    if confirmed:
        head = ["## 🎯 AFFECTED PROJECTS — AUTHORITATIVE LIST FROM DISCOVERY", "",
                "Discovery investigated the request against the live atlas + source and "
                "confirmed these are the ONLY projects whose code needs to change for this request:", ""]
    else:
        term = (route or {}).get("term") or ""
        head = ["## 🎯 AFFECTED PROJECTS — DISCOVERY'S BEST GUESS (must be confirmed)", "",
                "Discovery could NOT confirm the target"
                + (f" (no connected project has \"{term}\")" if term else "")
                + ". This is a best guess — must be confirmed by the user. Do NOT write that the "
                "request explicitly refers to these projects; "
                + ("never mention this guess, discovery, exploration or your confidence in the intent or any "
                   "todo field — the plan card asks the owner about the project itself:" if _owner_card()
                   else "state the doubt in the intent:"), ""]
    lines = head + [f"  • {name_by_pid.get(pid, pid)} ({pid})" for pid in affected]
    lines += ["", "Routing rules — both directions:",
              "  • Every todo's `edit_project_ids` MUST be a subset of the list above.",
              "  • Every project above MUST be covered by at least one todo's `edit_project_ids`."]
    if confirmed:
        lines += ["  • Projects NOT in this list were investigated and proven irrelevant — do NOT "
                  "route work there even if their name looks related to the request.", "",
                  "Trust discovery's evidence over project NAMES — names are human-set and can "
                  "mislead (a project called 'Backend V2' may host curriculum, not the API the "
                  "request implies)."]
    else:
        lines += ["  • A project the request names explicitly always wins over this guess."]
    return "\n".join(lines)


def spec_ambiguity_floor() -> float:
    """brain's spec_generation ambiguity floor: spec-ambiguity-floor, raised to the
    confidence floor while a target question is open (point 5: ask, don't walk)."""
    try:
        floor = 0.0
    except (TypeError, ValueError) as e:
        _log.debug("route_target.bad_ambiguity_floor", error=str(e)[:80])
        floor = 0.0
    if _SPEC_ASK_OPEN.get():
        try:
            from v2.chain_walker import get_confidence_floor  # noqa: PLC0415
            floor = max(floor, float(get_confidence_floor()))
        except Exception as e:  # noqa: BLE001
            _log.debug("route_target.floor_failed", error=str(e)[:120])
            floor = max(floor, DEFAULT_THRESHOLD / 100.0)
    return floor


# ── the plan card (point 6) ──────────────────────────────────────────────

def _target_pids(todos: Optional[list]) -> list[str]:
    out: list[str] = []
    for t in todos or []:
        if not isinstance(t, dict):
            continue
        d = t.get("data") if isinstance(t.get("data"), dict) else {}
        found: list[str] = []
        for src in (t, d):
            for key in ("edit_project_ids", "project_ids"):
                found += [str(p) for p in (src.get(key) or []) if p]
            if found:
                break
        out += [p for p in found if p not in out]
    return out


def decorate_card(card: str, todos: Optional[list], projects: Optional[dict],
                  route: Optional[dict], tenant_id: str = "") -> str:
    """'🎯 Will change: <Project> (<org/repo>)' under the first line; when the target
    is a guess, one 'I couldn't find …; I'm assuming …' line, and the tail's ✅
    becomes [That's right] plus [Choose another project]. Unchanged when the flag
    is off or no target project is known."""
    if not card or not isinstance(route, dict) or not enabled(tenant_id):
        return card   # no routing record (discovery didn't run) → the card as before
    projects = projects or {}
    pids = [p for p in _target_pids(todos) if str((projects.get(p) or {}).get("name") or "").strip()]
    if not pids:
        return card   # never show a raw project id
    parts = []
    for pid in pids[:4]:
        p = projects.get(pid) or {}
        repos = repo_fulls(p)
        name = str(p.get("name")).strip()
        parts.append(f"{name} ({', '.join(repos[:2])})" if repos else name)
    lines = card.split("\n")
    add = [f"🎯 Will change: {'; '.join(parts)}"]
    guess = isinstance(route, dict) and route.get("status") == "guess"
    if guess:
        names = ", ".join(str((projects.get(p) or {}).get("name")) for p in pids[:4])
        term = (route or {}).get("term") or ""
        add.append(f"I couldn't find \"{term}\" in your connected projects; I'm assuming {names}."
                   if term else f"I'm not sure this is the right project; I'm assuming {names}.")
    if isinstance(route, dict) and route.get("status") == "indexed" and route.get("indexed_pid") in projects:
        n = int((route.get("hits") or {}).get(route["indexed_pid"]) or 0)
        add.append(f"Found \"{route.get('term')}\" in {projects[route['indexed_pid']].get('name')}"
                   + (f" ({n} places in its code)." if n else "."))
    lines[1:1] = add
    if guess:
        for i in range(len(lines) - 1, -1, -1):
            if lines[i].startswith("✅ "):
                lines[i] = "✅ That's right — go"
                lines.insert(i + 1, f"{CHOOSE_EMOJI} Choose another project")
                break
    return "\n".join(lines)


def route_for_session(session_id: str) -> Optional[dict]:
    if not session_id:
        return None
    try:
        from v2.orchestration import session_manager as _sm  # noqa: PLC0415
        r = _session_data(_sm.get_session_by_id(session_id)).get("discovery_route")
        return r if isinstance(r, dict) else None
    except Exception as e:  # noqa: BLE001
        _log.debug("route_target.route_lookup_failed", error=str(e)[:120])
        return None
