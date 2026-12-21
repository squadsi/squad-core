"""initiatives/kickoff_context.py — ground the kickoff in the tenant's code.

Kickoff quality fix 2026-10-26 (owner run on Acme, "The funnels in
acme"): Squad said "Main App is not in the repo list" and "the AI
project's API is not yet defined" while the workspace HAS "Acme Main App"
and a live "Acme AI Project" whose code index lists POST
ai/funnel/compose-step, POST ai/magic/generate-page, …

  * detect(text, repos, exclude)  — repos the user names (or that are relevant
                                    by name: "Main App", "the AI project",
                                    "Funnel Back") → tenant repos. Pure.
  * code_facts(tenant_id, repo)   — a few cited facts from the atlas code
                                    index of one repo: API endpoints, route
                                    count, design-system files, and where the
                                    tenant keys the user mentions (academyId)
                                    are used. Read-only, bounded, never raises.
  * id_terms(text)                — identifier-like keys in the user's words
                                    (academyId, academy_id, tenantId). Pure.

Context repos are READ-ONLY context (initiative_repos.role = 'context'): the
kickoff and the inventory read them; they are never change targets.
"""
from __future__ import annotations

import re
from typing import Iterable, Optional

from observability.logging import get_logger

log = get_logger(__name__)

_MIN_KEY = 5            # a bare key shorter than this needs an exact word match
_MAX_FACTS = 6
_STMT_TIMEOUT = "3s"
_TRIVIAL_EP = re.compile(r"^(GET|HEAD|POST|PUT|DELETE|PATCH)?\s*/?(\*|healthz?|robots\.txt|"
                         r"sitemap\.xml|llms\.txt|favicon\.ico)?$", re.I)
_DS_PATH = re.compile(r"(design[-_ ]?system|design[-_]?tokens|/theme|/styles?/|shared/ui|ui-kit|"
                      r"/components/ui|_variables\.scss)", re.I)
_DOC_PATH = re.compile(r"(\.md$|\.json$|^docs/|/docs/|^md_files/|\.agents/)", re.I)
_ID_TERM = re.compile(r"\b([A-Za-z][A-Za-z0-9]*?)(?:[_-](?:id|Id|ID)|(?<=[a-z0-9])(?:Id|ID))\b")


def _tokens(s: str) -> list[str]:
    out = []
    s = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", s or "")   # FunnelsBack → Funnels Back
    for w in re.findall(r"[a-z0-9]+", s.lower()):
        if len(w) > 3 and w.endswith("s"):
            w = w[:-1]
        out.append(w)
    return out


def _common_words(repos: list[dict]) -> set:
    """Words shared by most repo names of the tenant ('acme'): they
    don't identify a repo, so "Main App" may name "Acme Main App"."""
    counts: dict = {}
    for r in repos:
        for w in set(_tokens(r.get("name") or "")):
            counts[w] = counts.get(w, 0) + 1
    n = len(repos)
    return {w for w, c in counts.items() if n >= 3 and c >= max(2, n // 2)}


def repo_keys(repo: dict, common: set) -> list[str]:
    """Match keys for a repo: the name without the shared words, joined
    (so 'Funnel Back' == 'FunnelsBack'), and the GitHub short names."""
    keys = []
    toks = [w for w in _tokens(repo.get("name") or "") if w not in common]
    if toks:
        keys.append("".join(toks))
    full = "".join(_tokens(repo.get("name") or ""))
    if full and full not in keys:
        keys.append(full)
    for gh in repo.get("github") or []:
        short = "".join(_tokens(str(gh).split("/")[-1]))
        if short and short not in keys:
            keys.append(short)
    return keys


def detect(text: str, repos: Iterable[dict], exclude: Iterable[str] = ()) -> list[dict]:
    """Tenant repos named in text (excluding project ids in exclude). Pure."""
    repos = [r for r in repos or [] if r.get("project_id")]
    skip = set(exclude or ())
    common = _common_words(repos)
    toks = _tokens(text)
    joined = "".join(toks)
    words = set(toks)
    hits: list = []
    for r in repos:
        if r["project_id"] in skip:
            continue
        pos = []
        for k in repo_keys(r, common):
            if len(k) < _MIN_KEY:
                if k in words:
                    pos.append(joined.find(k))
            elif k in joined:
                pos.append(joined.find(k))
        if pos:
            hits.append((min(pos), len(hits), r))
    return [r for _p, _i, r in sorted(hits, key=lambda x: (x[0], x[1]))]   # first mention first


def resolve_names(names: Iterable[str], repos: Iterable[dict],
                  exclude: Iterable[str] = ()) -> list[dict]:
    """LLM-reported system names → tenant repos (same matching). Pure."""
    repos = list(repos or [])
    out: list[dict] = []
    for n in names or []:
        for r in detect(str(n or ""), repos, exclude):
            if r not in out:
                out.append(r)
    return out


def id_terms(text: str) -> list[str]:
    """'academyId', 'academy_Id', 'tenant id' → ['academyid', 'academy_id']. Pure."""
    out: list[str] = []
    for m in _ID_TERM.finditer(text or ""):
        base = m.group(1)
        if len(base) < 3:
            continue
        for t in (f"{base}id".lower(), f"{base}_id".lower()):
            if t not in out:
                out.append(t)
    return out[:6]


def _best_path(paths: list) -> str:
    """A code file over docs / notes as the cited example."""
    code = sorted(p for p in paths if not _DOC_PATH.search(p or ""))
    return (code or sorted(paths))[0]


def _ep_label(name: str, path: str) -> str:
    return f"{name} ({path.rsplit('/', 1)[-1]})" if path else name


def facts_from_rows(name: str, *, nodes: int, kinds: dict, endpoints: list, ds_paths: list,
                    key_hits: dict) -> list[str]:
    """Pure: the cited fact lines of one repo from its atlas numbers."""
    lines: list[str] = []
    if not nodes:
        return [f"{name}: not indexed yet (no code facts)."]
    if nodes <= 3:
        lines.append(f"{name}: the code index has {nodes} file(s) — a new, almost empty repo.")
        return lines
    eps = [e for e in endpoints if not _TRIVIAL_EP.match((e.get("name") or "").strip())]
    if eps:
        shown = ", ".join(_ep_label(e["name"], e.get("file_path") or "") for e in eps[:8])
        lines.append(f"{name}: {len(eps)} API endpoint(s) in its code index, e.g. {shown}.")
    if kinds.get("route"):
        lines.append(f"{name}: {kinds['route']} UI route(s) (e.g. Angular routing modules).")
    code_ds = sorted((p for p in ds_paths if not _DOC_PATH.search(p)),
                     key=lambda p: (not re.search(r"design[-_ ]?system|design[-_]?tokens", p, re.I),
                                    p.endswith(".spec.ts"), p))
    doc_ds = [p for p in ds_paths if _DOC_PATH.search(p)]
    if code_ds or doc_ds:
        pick = (code_ds or doc_ds)[:3]
        lines.append(f"{name}: design-system / theme files: {', '.join(pick)}.")
    for term, (count, sample) in key_hits.items():
        if count:
            lines.append(f"{name}: '{term}' appears in {count}+ code item(s), e.g. {sample}.")
    return lines[:_MAX_FACTS]


def code_facts(tenant_id: str, repo: dict, terms: Iterable[str] = ()) -> list[str]:
    """Read-only, bounded atlas facts for one repo. Never raises ([] on error)."""
    pid, name = repo.get("project_id") or "", repo.get("name") or repo.get("project_id") or ""
    if not tenant_id or not pid:
        return []
    try:
        from atlas.db import tenant_cursor  # noqa: PLC0415
        with tenant_cursor(tenant_id) as cur:
            cur.execute(f"SET LOCAL statement_timeout = '{_STMT_TIMEOUT}'")
            cur.execute("SELECT kind, COUNT(*) AS n FROM project_atlas WHERE tenant_id = %s "
                        "AND project_id = %s GROUP BY kind", (tenant_id, pid))
            kinds = {r["kind"]: int(r["n"]) for r in cur.fetchall() or []}
            cur.execute("SELECT name, file_path FROM project_atlas WHERE tenant_id = %s AND "
                        "project_id = %s AND kind = 'endpoint' ORDER BY name LIMIT 60",
                        (tenant_id, pid))
            endpoints = [dict(r) for r in cur.fetchall() or []]
            cur.execute("SELECT DISTINCT file_path FROM project_atlas WHERE tenant_id = %s AND "
                        "project_id = %s AND kind = 'file' AND file_path ~* %s "
                        "ORDER BY file_path LIMIT 40", (tenant_id, pid, _DS_PATH.pattern))
            ds_paths = [r["file_path"] for r in cur.fetchall() or []]
            key_hits: dict = {}
            for term in list(terms or [])[:4]:
                cur.execute("SELECT file_path FROM project_atlas WHERE tenant_id = %s AND "
                            "project_id = %s AND (name ILIKE %s OR signature ILIKE %s) "
                            "LIMIT 201", (tenant_id, pid, f"%{term}%", f"%{term}%"))
                rows = [r["file_path"] for r in cur.fetchall() or []]
                if rows:
                    key_hits[term] = (len(rows), _best_path(rows))
        nodes = sum(kinds.values())
        return facts_from_rows(name, nodes=nodes, kinds=kinds, endpoints=endpoints,
                               ds_paths=ds_paths, key_hits=key_hits)
    except Exception as e:  # grounding is best effort; the kickoff never breaks on it
        log.warning("kickoff_code_facts_failed", tenant_id=tenant_id, project_id=pid,
                    error=str(e)[:200])
        return []


def facts_block(state: dict) -> str:
    """The CODE FACTS section of the LLM prompt (targets + context)."""
    facts = state.get("facts") or {}
    lines = []
    for pid, f in facts.items():
        role = f.get("role") or "target"
        for ln in f.get("lines") or []:
            lines.append(f"[{role}] {ln}")
    return "\n".join(lines[:40]) or "(no code facts)"


def has_endpoints(state: dict, name: str) -> bool:
    for f in (state.get("facts") or {}).values():
        if (f.get("name") or "").lower() == (name or "").lower() and any(
                "API endpoint" in ln for ln in f.get("lines") or []):
            return True
    return False


_MISSING = re.compile(r"(is not|isn'?t|not) (in|part of|among|on|included in) (the|your|this) "
                      r"(repo|project|work|list|selection)|not (yet )?(defined|known|available|"
                      r"linked|selected)|no (api|repo) (yet|exists)|does ?n[o']t exist|"
                      r"(isn'?t|is not|not) (connected|linked)", re.I)


# A code path cited by Squad ("shared/ui", "src/app/funnels/funnel.service.ts"):
# a slash path with a file extension, 3+ segments, or a well-known code folder
# first. Phase-4 dry run: an open-question proposal cited "shared/ui", which
# is nowhere in the code facts.
_PATH = re.compile(r"(?<![\w/.:@-])((?:[\w.-]+/)+[\w.-]+)(?![\w/])")
_CODE_DIRS = {"src", "app", "apps", "lib", "libs", "shared", "components", "pages", "api",
              "server", "client", "packages", "modules", "services", "styles", "assets",
              "frontend", "backend", "web", "ui", "core", "common", "routes", "models",
              "controllers", "views", "public", "config", "tests", "test", "scripts", "docs"}


def cited_paths(text: str) -> list[str]:
    """Code-path-like tokens in a line (URLs, 'and/or'-style words skipped). Pure."""
    out: list[str] = []
    for m in _PATH.finditer(text or ""):
        tok = m.group(1).strip(".")
        if "://" in tok or tok.lower().startswith(("http", "www.")):
            continue
        segs = [s for s in tok.split("/") if s]
        if len(segs) < 2:
            continue
        codey = (re.search(r"\.[a-z]{1,5}$", segs[-1], re.I) is not None or len(segs) >= 3
                 or segs[0].lower() in _CODE_DIRS)
        if codey and tok not in out:
            out.append(tok)
    return out


def _known_text(state: dict) -> str:
    parts = []
    for f in (state.get("facts") or {}).values():
        parts += list(f.get("lines") or [])
    parts += [t.get("text") or "" for t in state.get("turns") or [] if t.get("role") == "user"]
    return "\n".join(parts).lower()


def unknown_paths(text: str, state: dict) -> list[str]:
    """Paths the line cites that neither the code facts nor the customer
    mentioned (Squad made them up). Pure."""
    paths = cited_paths(text)
    if not paths:
        return []
    known = _known_text(state)
    out = []
    for p in paths:
        low = p.lower()
        tail = low.rsplit("/", 1)[-1]
        if low in known or (("." in tail) and f"/{tail}" in known):
            continue
        out.append(p)
    return out


def scrub_proposals(state: dict) -> int:
    """Drop open-question proposals (and suggestions) that cite code paths
    absent from the code facts — the question stays, the made-up path goes.
    Returns how many were dropped."""
    n = 0
    for o in state.get("open_questions") or []:
        if o.get("proposal") and unknown_paths(o["proposal"], state):
            o["proposal"] = ""
            n += 1
    alts = state.get("alternatives") or []
    keep = [a for a in alts if not unknown_paths(str(a), state)]
    n += len(alts) - len(keep)
    if alts:
        state["alternatives"] = keep
    return n


def ungrounded(text: str, state: dict) -> bool:
    """A Squad line that claims a context/target repo is missing, or that an
    API is undefined, while the code facts show it — or that cites a code path
    the facts never showed → drop it."""
    if unknown_paths(text, state):
        return True
    if not _MISSING.search(text or ""):
        return False
    low = (text or "").lower()
    names = [c.get("name") or "" for c in state.get("context_repos") or []] + list(
        state.get("repos") or [])
    common = {"acme"}
    for n in names:
        short = " ".join(w for w in n.lower().split() if w not in common)
        if n and (n.lower() in low or (short and short in low)):
            return True
    if re.search(r"\bapi\b", low) and any(
            has_endpoints(state, c.get("name") or "") for c in state.get("context_repos") or []):
        return True
    return False


def remember_facts(state: dict, repo: dict, role: str, lines: list[str],
                   now: Optional[str] = None) -> None:
    facts = state.setdefault("facts", {})
    facts[repo["project_id"]] = {"name": repo.get("name") or repo["project_id"], "role": role,
                                 "lines": list(lines or [])[:_MAX_FACTS], "at": now or ""}
    # bounded: at most 10 repos
    for k in list(facts)[:-10]:
        facts.pop(k, None)
