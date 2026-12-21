"""chat/resolver.py — which project does the user mean? (CHAT-UX-PLAN.md §2.3, P3)

No ini_ ids needed. resolve(tenant_id, user_id, ref_text, intent=...) →
Resolution(status = resolved | ambiguous | none).

Candidates: the tenant's projects (store.list_for_tenant), not-done first
(unless the intent is history), the user's own projects first, then by
recency. Signals, in order:
  1. an explicit 'ini_…' id (back-compat);
  2. exact / normalized name (case, punctuation, Arabic letter forms, the
     Arabic article 'ال');
  3. fuzzy: token overlap + difflib ratio (no pg_trgm needed);
  4. context: conversation_context.current_project_id (set whenever the user
     touches a project, gets or clicks a card for it) — when the ref is empty
     or generic ("it", "the project", "المشروع");
  5. exactly one project with an open decision card for this user → it.
One clear winner (score >= MATCH_MIN and a gap >= GAP to the next) is used
and echoed back; several close ones → an ambiguity card with up to 3
candidates + "Other…"; nothing → "I couldn't find that project".
"""
from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field
from typing import Optional

from observability.logging import get_logger

log = get_logger(__name__)

MATCH_MIN = 0.6
GAP = 0.15
MAX_CANDIDATES = 3
_DONE = ("done", "cancelled", "archived")
_STOP = {"the", "a", "an", "my", "our", "project", "projects", "for", "of", "on", "with", "and",
         "to", "in", "is", "it", "this", "that", "مشروع", "المشروع", "مشاريع", "تبع", "تبعي",
         "على", "علي", "عن", "في", "من", "و"}
_GENERIC = {"", "it", "this", "that", "the project", "project", "this project", "that project",
            "my project", "our project", "المشروع", "مشروع", "هالمشروع", "مشروعي", "مشروعنا",
            "هاد المشروع", "هذا المشروع", "هيدا المشروع", "now", "so far", "هلق"}


@dataclass
class Resolution:
    status: str                              # resolved | ambiguous | none
    project: Optional[dict] = None
    candidates: list = field(default_factory=list)
    score: float = 0.0
    via: str = ""                            # id | name | fuzzy | context | open_gate | only


def _norm(s: str) -> str:
    from chat.intents import norm  # noqa: PLC0415
    return re.sub(r"[^\w\s]", " ", norm(s)).strip()


def _tokens(s: str) -> list:
    out = []
    for t in _norm(s).split():
        for p in ("وال", "بال", "لل", "ال"):
            if t.startswith(p) and len(t) > len(p) + 1:
                t = t[len(p):]
                break
        if t and t not in _STOP:
            out.append(t)
    return out


def name_score(ref: str, name: str) -> float:
    """0..1 similarity of a typed reference and a project name."""
    a, b = _norm(ref), _norm(name)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    ta, tb = _tokens(ref), _tokens(name)
    if ta and tb and ta == tb:
        return 0.98
    sa, sb = set(ta), set(tb)
    overlap = len(sa & sb) / max(1, len(sb)) if sb else 0.0
    if sb and sb <= sa:
        # 2026-10-27 (owner): all the name's words, but reordered ('The funnels in
        # acme' vs 'Acme Funnels') or with extra words after it ('Acme
        # Funnels قرار قاعدة البيانات') is CLOSE, never exact (< 0.98) — only an
        # exact (normalized) name may win outright or tie
        overlap = 0.95 if sa == sb else 0.9
    elif sa and sa <= sb:
        overlap = max(overlap, 0.6 + 0.35 * len(sa) / max(1, len(sb)))
    # typo tolerance per token
    fuzzy_hits = 0
    for x in sa:
        if x in sb:
            fuzzy_hits += 1
            continue
        if any(difflib.SequenceMatcher(None, x, y).ratio() >= 0.8 for y in sb if len(y) > 2):
            fuzzy_hits += 1
    tok_fuzzy = min(1.0, fuzzy_hits / max(1, len(sb))) * (0.85 if fuzzy_hits else 0)
    ratio = difflib.SequenceMatcher(None, " ".join(ta) or a, " ".join(tb) or b).ratio()
    return round(max(overlap, tok_fuzzy, ratio * 0.95 if ratio >= 0.7 else ratio * 0.6), 3)


def best_name_score(ref: str, names: list) -> float:
    return max((name_score(ref, n) for n in names or [] if n), default=0.0)


def is_generic(ref: str) -> bool:
    return _norm(ref) in {_norm(g) for g in _GENERIC} or not _tokens(ref)


def _ordered(projects: list, user_id: str, intent: str) -> list:
    def key(p):
        done = (p.get("status") or "") in _DONE and intent != "history"
        mine = p.get("created_by") == user_id
        ts = p.get("updated_at") or p.get("created_at") or ""
        return (done, not mine, -_ts(ts))
    return sorted(projects, key=key)


def _ts(v) -> float:
    try:
        return v.timestamp()
    except AttributeError as e:
        log.debug("chat_resolver_bad_ts", error=str(e)[:80])
        return 0.0


def _open_gate_projects(tenant_id: str, user_id: str) -> list:
    try:
        from chat import cards, repo  # noqa: PLC0415
        acts = repo.open_for_user(tenant_id, user_id)
        return list(dict.fromkeys(a.get("initiative_id") for a in acts
                                  if a.get("initiative_id") and a.get("kind") in cards.A_KINDS))
    except Exception as e:
        log.debug("chat_resolver_open_gates_failed", error=str(e)[:160])
        return []


def _current(tenant_id: str, user_id: str) -> str:
    try:
        from chat import repo  # noqa: PLC0415
        return ((repo.ctx_get(tenant_id, user_id) or {}).get("current_project_id") or "")
    except Exception as e:
        log.debug("chat_resolver_ctx_failed", error=str(e)[:160])
        return ""


def resolve(tenant_id: str, user_id: str, ref_text: str, *, intent: str = "",
            projects: Optional[list] = None, current: Optional[str] = None,
            open_gates: Optional[list] = None, prefer_open_gate: bool = False) -> Resolution:
    """Never raises. projects / current / open_gates are injectable (tests)."""
    try:
        if projects is None:
            from initiatives import store  # noqa: PLC0415
            projects = store.list_for_tenant(tenant_id, limit=50)
        projects = _ordered(list(projects or []), user_id, intent)
        by_id = {p["id"]: p for p in projects}
        ref = (ref_text or "").strip()
        m = re.search(r"\bini_[A-Za-z0-9_\-]{2,40}\b", ref)
        if m:
            p = by_id.get(m.group(0))
            if not p and projects is not None:
                return Resolution("none", via="id")
            return Resolution("resolved", p, [p], 1.0, "id")
        if not projects:
            return Resolution("none")
        if not is_generic(ref):
            scored = sorted(((name_score(ref, p.get("name") or ""), i, p)
                             for i, p in enumerate(projects)), key=lambda x: (-x[0], x[1]))
            top = [x for x in scored if x[0] >= MATCH_MIN]
            if top:
                best = top[0]
                nxt = top[1][0] if len(top) > 1 else 0.0
                if best[0] - nxt >= GAP or best[0] >= 0.98 and nxt < 0.98:
                    via = "name" if best[0] >= 0.98 else "fuzzy"
                    return Resolution("resolved", best[2], [best[2]], best[0], via)
                return Resolution("ambiguous", None, [x[2] for x in top[:MAX_CANDIDATES]],
                                  best[0], "fuzzy")
            return Resolution("none", None, [], scored[0][0] if scored else 0.0, "fuzzy")
        # generic / empty reference → context, then the open gate, then "only one"
        gates = open_gates if open_gates is not None else _open_gate_projects(tenant_id, user_id)
        gates = [g for g in gates if g in by_id]
        if prefer_open_gate and len(gates) == 1:
            return Resolution("resolved", by_id[gates[0]], [by_id[gates[0]]], 0.9, "open_gate")
        cur = current if current is not None else _current(tenant_id, user_id)
        if cur and cur in by_id:
            return Resolution("resolved", by_id[cur], [by_id[cur]], 0.9, "context")
        if len(gates) == 1:
            return Resolution("resolved", by_id[gates[0]], [by_id[gates[0]]], 0.85, "open_gate")
        live = [p for p in projects if (p.get("status") or "") not in _DONE]
        if len(live) == 1:
            return Resolution("resolved", live[0], [live[0]], 0.8, "only")
        if not live and len(projects) == 1:   # one (ended) project: never "which one?"
            return Resolution("resolved", projects[0], [projects[0]], 0.7, "only")
        pool = [by_id[g] for g in gates] or live or projects
        return Resolution("ambiguous", None, pool[:MAX_CANDIDATES], 0.0, "context")
    except Exception as e:
        log.warning("chat_resolver_failed", tenant_id=tenant_id, error=str(e)[:200])
        return Resolution("none")


def remember(tenant_id: str, user_id: str, project_id: str) -> None:
    """conversation_context.current_project_id — never raises."""
    if not (tenant_id and user_id and project_id):
        return
    try:
        from chat import repo  # noqa: PLC0415
        repo.ctx_touch(tenant_id, user_id, project_id=project_id)
    except Exception as e:
        log.debug("chat_resolver_remember_failed", error=str(e)[:160])


MAX_NAME_WORDS = 10


def is_done(p: dict) -> bool:
    return (p.get("status") or "") in _DONE


def _exact_hits(head: str, projects: list, prefer_live: bool) -> list:
    """Projects whose name IS head (normalized, >= 0.98). prefer_live (mutating
    commands, 2026-10-27): a live project wins over ended ones with the same
    name; then a literal (1.0) name wins over a stop-word variant (0.98)."""
    scored = [(name_score(head, p.get("name") or ""), p) for p in projects]
    hits = [(s, p) for s, p in scored if s >= 0.98]
    if prefer_live:
        hits = [(s, p) for s, p in hits if not is_done(p)] or hits
    if len(hits) > 1:
        exact = [(s, p) for s, p in hits if s >= 1.0]
        if len(exact) == 1:
            hits = exact
    return [p for _s, p in hits]


def _heads(s: str) -> list:
    """(head, tail) pairs, the longest leading word run first (a 'name: …' split
    first) — '/project change Acme Funnels قرار قاعدة البيانات' tries the
    whole text, then shorter prefixes, so the longest project name wins."""
    out = []
    if ":" in s:
        head, tail = s.split(":", 1)
        out.append((head, tail.strip()))
    words = s.split()
    out += [(" ".join(words[:n]), " ".join(words[n:]).strip())
            for n in range(min(MAX_NAME_WORDS, len(words)), 0, -1)]
    return out


def leading_name_ties(rest: str, projects: list, prefer_live: bool = False) -> list:
    """Several projects whose name (exactly, normalized) leads the text —
    '/project change The funnels: …' with two 'The funnels' → both (the
    caller asks with buttons; 2026-10-26: name resolution never guesses).
    prefer_live: ended projects never tie with a live one of that name."""
    s = (rest or "").strip()
    if not s or not projects:
        return []
    for head, _tail in _heads(s):
        hits = _exact_hits(head, projects, prefer_live)
        if len(hits) > 1:
            return _ordered(hits, "", "")[:MAX_CANDIDATES]
        if hits:
            return []
    return []


def strip_leading_name(rest: str, name: str) -> str:
    """The text after a leading project name (and an optional ':')."""
    s = (rest or "").strip()
    if ":" in s and name_score(s.split(":", 1)[0], name) >= 0.98:
        return s.split(":", 1)[1].strip()
    words = s.split()
    for n in range(min(MAX_NAME_WORDS, len(words)), 0, -1):
        if name_score(" ".join(words[:n]), name) >= 0.98:
            return " ".join(words[n:]).strip()
    return s


def split_leading_name(rest: str, projects: list, prefer_live: bool = False) -> tuple:
    """'/project change Notes search: add X' → (project, 'add X') when the
    text before ':' (or the longest leading word run) names a project exactly
    (normalized); else (None, rest). 2026-10-27 (owner): the args after the
    name may be Arabic ('/project change Acme Funnels قرار قاعدة البيانات');
    prefer_live (mutating commands): a live project with that exact name wins
    over ended ones, and a reordered / longer name is never an exact match."""
    s = (rest or "").strip()
    if not s or not projects:
        return None, s
    for head, tail in _heads(s):
        hits = _exact_hits(head, projects, prefer_live)
        if len(hits) == 1:
            return hits[0], tail
        if hits:   # same name twice: the caller asks (leading_name_ties)
            return None, s
    if ":" in s:   # 'Notes serch: add X' — a clear fuzzy name before ':'
        head, tail = s.split(":", 1)
        pool = ([p for p in projects if not is_done(p)] or projects) if prefer_live else projects
        r = resolve("", "", head, projects=pool, current="", open_gates=[])
        if r.status == "resolved" and r.via in ("name", "fuzzy", "id") and r.score >= 0.8:
            return r.project, tail.strip()
    return None, s
