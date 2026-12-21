"""v2/graphify_grounding.py — deterministic code-graph grounding for discovery (Sx).

Discovery keeps failing to LOCALIZE a free-text request to the file:line that
implements it (the canned "فينك تحددلي الصفحة؟" clarification, spec_orchestrator.py
:3306) — its atlas search across all repos comes back empty/ungrounded. A pilot
(2026-10-16) proved the open-source `graphify` tool (local, deterministic tree-sitter
AST → a queryable code graph, no vector store) localizes the EXACT failures discovery
missed: the Student-Portal case-study type-9 bug (resource.component.html:L87-96), the
Panel coupon dialog, the v1API coupon entity+service — 3/3 of the groundable cases,
file:line, vs discovery's 0. The one gap: graphify is Arabic-blind (no embeddings) —
it grounds only AFTER the request's concepts are turned into English symbol terms.

This module is the PURE query layer over a graphify `graph.json` (NetworkX node-link):
given English concept/symbol TERMS (extracted upstream by the LLM — Slice 2 wires that
in), rank the graph's nodes and return file:line LOCALIZATIONS, each with WHY it
matched. No graphify CLI needed at query time — only to BUILD the graph (Slice 2 infra).
Deterministic, best-effort, never raises.

Shadow-first: (off | shadow | on; default off). `shadow`
logs what graphify WOULD localize alongside atlas discovery (zero behaviour change) so
we can measure hit-rate on live specs before binding it as a discovery grounding
source. UNWIRED here — this is the engine.
"""
from __future__ import annotations

import json
import re
from collections import Counter
from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.graphify_grounding")

# ── graphify graph.json node fields we read (verified from a real run) ──
#   id, label, norm_label, _callable, _callable_class, file_type ('code' |
#   'rationale' | 'concept'), source_file, source_location ('L210'), metadata
# links: {source, target, relation, confidence, source_location, ...}

_LINE_RE = re.compile(r"L?(\d+)")
_TOKEN_RE = re.compile(r"[A-Za-z0-9]+")
# camelCase / PascalCase / letter↔digit boundaries. graphify's `norm_label` is only
# lowercased (NO word split) — `CaseStudiesComponent` → `casestudiescomponent` — so we
# MUST split the original label ourselves, and also substring-match the concatenated
# norm like graphify's own query (serve.py `if t in norm_label`). (fable: the real
# codebases are camelCase/.NET, so token-only matching missed every pilot target.)
_CASE_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Za-z])(?=[0-9])")


def grounding_mode() -> str:
    """off | shadow | on (default ON — shipped active, per the
    founder rule 'no shadow-parked features'; flip to off for instant rollback)."""
    return "on"


def _case_split_tokens(s) -> list:
    """Tokenize a symbol, splitting camelCase/PascalCase/snake/kebab + digit runs:
    `CaseStudiesComponent`→[case,studies,component], `getCouponByCode`→[get,coupon,
    by,code], `MAS_USR_Balance`→[mas,usr,balance]."""
    s2 = _CASE_BOUNDARY.sub(" ", str(s or ""))
    return [t.lower() for t in _TOKEN_RE.findall(s2) if t]


def _haystacks(node: dict):
    """(symbol_tokens, norm_haystack, path_tokens, path_haystack) for matching."""
    label = str(node.get("label") or "")
    sym_tokens = set(_case_split_tokens(label)) | set(_case_split_tokens(node.get("norm_label") or ""))
    norm_hay = (str(node.get("norm_label") or "").lower() + " " + label.lower())
    path = str(node.get("source_file") or "")
    return sym_tokens, norm_hay, set(_case_split_tokens(path)), path.lower()


def _term_rank(tk: str, sym_tokens: set, norm_hay: str, path_tokens: set, path_hay: str) -> int:
    """2 = symbol hit (case-split token OR substring of the concatenated norm, like
    graphify), 1 = path-only hit, 0 = miss. Length guards stop tiny-substring noise."""
    if tk in sym_tokens or (len(tk) >= 3 and tk in norm_hay):
        return 2
    if tk in path_tokens or (len(tk) >= 4 and tk in path_hay):
        return 1
    return 0


def _line_of(node: dict) -> int:
    m = _LINE_RE.search(str(node.get("source_location") or ""))
    return int(m.group(1)) if m else 0


def _degrees(links) -> Counter:
    """Node degree from the link list (hub importance). O(E), once per query."""
    deg: Counter = Counter()
    for e in (links or []):
        if not isinstance(e, dict):
            continue
        s, t = e.get("source"), e.get("target")
        if s is not None:
            deg[s] += 1
        if t is not None:
            deg[t] += 1
    return deg


def score_node(node: dict, term_tokens: set) -> tuple:
    """Rank key for a node vs the query's English term tokens. Pure.

    Returns (match, callable_bonus, code_bonus) — higher is better. `match` sums, per
    query token, 2 for a symbol hit (case-split token or substring of the norm) and 1
    for a path-only hit, so we localize on the concept, not just a folder name. 0 → not
    a hit."""
    if not isinstance(node, dict):
        return (0, 0, 0)
    sym_tokens, norm_hay, path_tokens, path_hay = _haystacks(node)
    match = sum(_term_rank(tk, sym_tokens, norm_hay, path_tokens, path_hay) for tk in term_tokens)
    callable_bonus = 1 if node.get("_callable") else 0
    code_bonus = 1 if (node.get("file_type") or "code") == "code" else 0
    return (match, callable_bonus, code_bonus)


def query_graph(graph: dict, terms, *, limit: int = 10,
                dedupe_by_file: bool = True) -> list:
    """Rank the graph's nodes against English concept/symbol `terms` → localizations.

    Each hit: {symbol, file, line, kind, score, matched}. `dedupe_by_file` keeps the
    single best symbol per file (what a planner wants: WHICH files). Pure; never
    raises on a malformed graph (returns [])."""
    try:
        nodes = (graph or {}).get("nodes") or []
        links = (graph or {}).get("links") or (graph or {}).get("edges") or []
        term_tokens = set()
        for t in (terms or []):
            term_tokens.update(_case_split_tokens(t))
        if not term_tokens or not nodes:
            return []
        deg = _degrees(links)
        scored = []
        for n in nodes:
            if not isinstance(n, dict):
                continue
            file = str(n.get("source_file") or "").strip()
            if not file:
                continue  # a node with no file can't be a LOCALIZATION (fable: concept nodes)
            sym_tokens, norm_hay, path_tokens, path_hay = _haystacks(n)
            per_term = {tk: _term_rank(tk, sym_tokens, norm_hay, path_tokens, path_hay) for tk in term_tokens}
            match = sum(per_term.values())
            if match <= 0:
                continue
            cb = 1 if n.get("_callable") else 0
            codeb = 1 if (n.get("file_type") or "code") == "code" else 0
            nid = n.get("id")
            scored.append((
                (match, codeb, cb, deg.get(nid, 0)),  # sort key
                {
                    "symbol": n.get("label") or n.get("norm_label") or str(nid),
                    "file": file,
                    "line": _line_of(n),
                    "kind": ("callable" if cb else (n.get("file_type") or "code")),
                    "score": match,
                    "sym": any(r >= 2 for r in per_term.values()),  # a real SYMBOL hit (not 2 path hits)
                    "matched": sorted(tk for tk, r in per_term.items() if r > 0),
                },
            ))
        scored.sort(key=lambda x: x[0], reverse=True)
        out = []
        seen_files = set()
        for _key, hit in scored:
            if dedupe_by_file:
                f = hit["file"]
                if f and f in seen_files:
                    continue
                seen_files.add(f)
            out.append(hit)
            if len(out) >= max(1, int(limit)):
                break
        return out
    except Exception as e:  # noqa: BLE001 — best-effort grounding, never breaks discovery
        _log.debug("graphify_grounding.query_failed", error=type(e).__name__)
        return []


def localize(graph_source, terms, *, limit: int = 10) -> list:
    """Query a graphify graph given either a loaded dict or a path to graph.json.
    Best-effort; never raises."""
    try:
        if isinstance(graph_source, dict):
            graph = graph_source
        else:
            with open(str(graph_source), encoding="utf-8") as fh:
                graph = json.load(fh)
    except Exception as e:  # noqa: BLE001
        _log.debug("graphify_grounding.load_failed", error=type(e).__name__)
        return []
    return query_graph(graph, terms, limit=limit)


def is_grounded(hits, *, min_score: int = 2) -> bool:
    """A grounding is 'real' only when at least one hit matched a SYMBOL (`sym` — a
    single term scored 2 on the identifier, NOT two coincidental folder-name path
    hits summing to 2; fable R-minor) AND carries a file (not a file-less concept
    node). Keeps the hit-rate honest — the concept, not the directory."""
    return any(
        isinstance(h, dict) and h.get("sym") and h.get("score", 0) >= min_score
        and str(h.get("file") or "").strip()
        for h in (hits or [])
    )


def shadow_record(*, request_terms, graphify_hits, atlas_grounded: Optional[bool],
                  log=None) -> dict:
    """Build (and optionally log) the shadow comparison payload: what graphify WOULD
    localize vs whether atlas discovery grounded. No behaviour change. Pure builder;
    the `log` callback (if given) is where it's emitted. Never raises."""
    payload = {
        "terms": list(request_terms or [])[:12],
        "graphify_grounded": is_grounded(graphify_hits),
        "graphify_top": [
            {"file": h.get("file"), "line": h.get("line"), "symbol": h.get("symbol")}
            for h in (graphify_hits or [])[:5] if isinstance(h, dict)
        ],
        "atlas_grounded": atlas_grounded,
    }
    if callable(log):
        try:
            log(payload)
        except Exception as e:  # noqa: BLE001
            _log.debug("graphify_grounding.shadow_log_failed", error=type(e).__name__)
    return payload


__all__ = [
    "grounding_mode", "score_node", "query_graph", "localize",
    "is_grounded", "shadow_record",
]
