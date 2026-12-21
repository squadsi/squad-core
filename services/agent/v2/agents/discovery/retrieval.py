"""Workspace-wide retrieval evidence for Discovery.

Before the agentic loop runs, the index is asked a deterministic
question: where, across EVERY connected project, do this request's
terms already appear? The answer is injected into the discovery
prompt as a factual starting map.

This is the steering half of the discovery fix. Discovery used to
pick the relevant project by guessing from its name ("v1" = old →
skip) — which excluded the project that actually held the code. Now
the index does the routing: a `funnel` query returns hundreds of
symbol hits in the project that owns the funnel module and zero in
the one that doesn't, so discovery starts where the evidence is.

Best-effort: any failure returns "" — the seed is enrichment, never
a blocker.
"""
from __future__ import annotations

import re

from observability.logging import get_logger

from .models import WorkspaceProject

_log = get_logger("squadcode.discovery.retrieval")

# Generic words that appear in every codebase — they carry no routing
# signal, so they are dropped from the term set.
_STOPWORDS = frozenset({
    "the", "and", "with", "this", "that", "from", "when", "where",
    "must", "like", "into", "have", "will", "should", "would", "page",
    "user", "data", "system", "code", "file", "files", "name", "value",
    "create", "update", "delete", "list", "type", "test", "tests",
    "function", "class", "method", "error", "errors", "module", "step",
    "steps", "mode", "modes", "basic", "advanced", "send", "save",
    "button", "form", "field", "fields", "next", "back", "done", "then",
})
# 3-letter words that carry no routing signal (routefix 2026-11-10: the floor
# was 4 chars, so a 3-letter system name — "mcp", "sso", "crm" — was never
# looked up at all; S-Q45HCN guessed Super Agent while the index held 95 "mcp"
# symbols in B2b Servicee).
_STOP3 = frozenset({
    "the", "and", "for", "new", "add", "get", "set", "all", "any", "can", "not", "but",
    "you", "our", "use", "via", "one", "two", "app", "web", "url", "ids", "bug", "fix",
    "run", "end", "yes", "now", "see", "way", "why", "how", "who", "has", "had", "was",
    "are", "its", "out", "off", "put", "top", "old", "per", "etc", "may", "let", "too",
    "own", "ask", "try", "few", "lot", "non", "pre", "sub", "max", "min", "sum", "log",
    "row", "key", "map", "box", "tab", "img", "css", "sql", "xml", "dto", "api", "com",
    "www", "http", "net", "org", "she", "her", "him", "his", "they", "did", "does", "get",
    "got", "make", "same", "also", "want", "need", "like", "from", "into", "only", "more",
})
_TERM_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{2,}")
# Hyphen/underscore compounds — "Opt-In" → "optin", "lead_capture" → ...
_COMPOUND_RE = re.compile(r"[A-Za-z]{2,}[-_][A-Za-z]{2,}")
_MAX_TERMS = 10
_PER_TERM_LIMIT = 150  # name-only fallback cap (the path-aware count is uncapped)


def _extract_terms(message: str) -> list[str]:
    """Distinctive latin-script tokens (≥3 chars) from the request,
    deduped, stopwords removed, capped. Order-preserving. Compound
    forms (`Opt-In`) are also folded in joined (`optin`)."""
    out: list[str] = []
    seen: set[str] = set()

    def _add(tok: str) -> None:
        t = tok.lower()
        if len(t) < 3 or t in _STOPWORDS or t in _STOP3 or t in seen:
            return
        seen.add(t)
        out.append(t)

    msg = message or ""
    # Joined compounds first — they tend to be the distinctive terms.
    for comp in _COMPOUND_RE.findall(msg):
        _add(comp.replace("-", "").replace("_", ""))
    for tok in _TERM_RE.findall(msg):
        _add(tok)
    return out[:_MAX_TERMS]


_OWNER_SHARE = 0.8
_OWNER_MIN = 3


def term_hits(tenant_id: str, workspace_id: str, term: str) -> dict:
    """{project_id: count} of atlas nodes whose NAME or FILE PATH contains the
    term (case-insensitive) — identifiers, enum members, namespaces, folder and
    package names (mcp_server/, b2bservice/mcp_auth.py). {} on any failure."""
    if not (tenant_id and workspace_id and term):
        return {}
    try:
        from atlas.db import tenant_cursor  # noqa: PLC0415
        like = f"%{term}%"
        with tenant_cursor(tenant_id) as cur:
            cur.execute(
                "SELECT project_id, COUNT(*) AS n FROM project_atlas "
                "WHERE tenant_id = %s AND workspace_id = %s "
                "AND (name ILIKE %s OR file_path ILIKE %s) GROUP BY project_id",
                (tenant_id, workspace_id, like, like),
            )
            rows = cur.fetchall() or []
        return {str(r["project_id"]): int(r["n"]) for r in rows if r.get("project_id")}
    except Exception as e:  # noqa: BLE001
        _log.warning("discovery.retrieval.term_hits_failed", term=term, err=str(e)[:160])
        return {}


def term_owner(hits: dict) -> str:
    """PURE. The project that clearly owns a term in the index (≥3 hits and ≥80%
    of all hits), else ''."""
    total = sum(int(v or 0) for v in (hits or {}).values())
    if not total:
        return ""
    pid, n = max(hits.items(), key=lambda kv: int(kv[1] or 0))
    return pid if n >= _OWNER_MIN and n / total >= _OWNER_SHARE else ""


def workspace_term_evidence(
    *,
    tenant_id: str,
    workspace_id: str,
    message: str,
    projects: list[WorkspaceProject],
) -> str:
    """Per-project counts of where the request's terms appear in the
    indexed symbol graph (project_atlas), across EVERY connected
    project. Returns a prompt block, or "" on any failure / no terms.
    """
    if not (tenant_id and workspace_id):
        return ""
    terms = _extract_terms(message)
    if not terms:
        return ""
    try:
        from atlas.db import lookup as _atlas_lookup
    except Exception:
        return ""

    pid_name = {p.id: (p.name or p.id) for p in projects}
    tally: dict[str, dict[str, int]] = {}  # project_id -> {term -> count}
    owners: list[str] = []
    for term in terms:
        per = term_hits(tenant_id, workspace_id, term)
        if not per:   # path query failed / nothing → the name-only lookup (legacy)
            try:
                nodes = _atlas_lookup(
                    tenant_id, workspace_id=workspace_id,
                    name=term, limit=_PER_TERM_LIMIT,
                )
            except Exception as e:  # noqa: BLE001
                _log.warning(
                    "discovery.retrieval.lookup_failed",
                    term=term, err=str(e)[:160],
                )
                continue
            for n in nodes:
                pid = getattr(n, "project_id", "") or ""
                if pid:
                    per[pid] = per.get(pid, 0) + 1
        for pid, c in per.items():
            pt = tally.setdefault(pid, {})
            pt[term] = pt.get(term, 0) + int(c)
        own = term_owner(per)
        if own:
            owners.append(f"  → \"{term}\" lives in {own} ({pid_name.get(own, own)}): "
                          f"{per[own]} of {sum(per.values())} index hits. Search THAT project "
                          f"for it first (plain, case-insensitive term — no (?i) flags).")
    _log.info("discovery.retrieval.terms", terms=terms, projects_hit=len(tally),
              owners=len(owners))

    if not tally:
        return ""

    ranked = sorted(
        tally.items(), key=lambda kv: sum(kv[1].values()), reverse=True,
    )
    lines: list[str] = []
    for pid, counts in ranked:
        total = sum(counts.values())
        capped = "+" if any(c >= _PER_TERM_LIMIT for c in counts.values()) else ""
        top = ", ".join(
            f"{t}({c})"
            for t, c in sorted(counts.items(), key=lambda x: x[1], reverse=True)[:6]
        )
        lines.append(
            f"  {pid} ({pid_name.get(pid, pid)}) — {total}{capped} matches: {top}"
        )
    zero = [p.id for p in projects if p.id not in tally]
    if zero:
        lines.append(
            "  0 matches: "
            + ", ".join(f"{pid} ({pid_name.get(pid, pid)})" for pid in zero)
        )

    if owners:
        lines += ["", "TERM OWNERS — a term the request names that one project clearly owns:"] + owners
    return (
        "INDEX EVIDENCE — where this request's terms already appear in "
        "the indexed code (symbol graph), across every connected "
        "project:\n"
        + "\n".join(lines)
        + "\n\nThis is a starting map, not a verdict. Begin investigating "
        "the project(s) with the most matches; a project with 0 matches "
        "is unlikely to own this code — but every connected project "
        "stays readable if evidence leads there. Do NOT decide relevance "
        "from a project's name."
    )
