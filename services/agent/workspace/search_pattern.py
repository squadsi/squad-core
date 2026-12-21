"""workspace/search_pattern.py — make an LLM-written search query mean what it says
on the grep -E (POSIX ERE) engine and on the ILIKE index fallback.

routefix 2026-11-10 (S-Q45HCN, root cause of the "no 'mcp' in any of the 13
projects" miss): discovery swept every project with `(?i)mcp` — a PCRE inline
flag. GNU grep -E does not support it: it only warns ("? at start of expression")
and searches the literal "?imcp", and the index fallback ILIKE'd the literal
"(?i)mcp". Twelve projects answered "No matches" — including B2b Servicee, whose
index held 95 "mcp" symbols (mcp_server/, b2bservice/mcp_auth.py).

normalize(): inline case flags → grep -i; digit classes → [0-9] / [^0-9]; plus the plain
literals of the query for the index fallback (an alternation of literals → each).
PURE.
"""
from __future__ import annotations

import re

_INLINE_FLAGS = re.compile(r"\(\?[imsx]+\)")
_INLINE_GROUP = re.compile(r"\(\?[imsx]+:")
_META = re.compile(r"[\\.^$*+?()\[\]{}|]")


def normalize(pattern: str) -> tuple[str, bool, list[str]]:
    """(ERE pattern, ignore_case, literals for the index fallback)."""
    p = str(pattern or "")
    ignore_case = False
    for m in _INLINE_FLAGS.finditer(p):
        ignore_case = ignore_case or "i" in m.group(0)
    for m in _INLINE_GROUP.finditer(p):
        ignore_case = ignore_case or "i" in m.group(0)
    p = _INLINE_FLAGS.sub("", p)
    p = _INLINE_GROUP.sub("(", p)
    p = p.replace("\\d", "[0-9]").replace("\\D", "[^0-9]")
    return p, ignore_case, literals(p)


def literals(pattern: str) -> list[str]:
    """The plain strings a query is made of: 'a' → ['a']; 'a|b|c' → ['a','b','c'];
    '(a|b)' → ['a','b']; anything with other regex syntax → [] (no literal fallback)."""
    p = str(pattern or "").strip()
    if p.startswith("(") and p.endswith(")") and p.count("(") == 1 and p.count(")") == 1:
        p = p[1:-1]
    parts = [s.strip() for s in p.split("|")]
    if not parts or any(not s or _META.search(s) for s in parts):
        return []
    out: list[str] = []
    for s in parts:
        if s.lower() not in {o.lower() for o in out}:
            out.append(s)
    return out[:6]


def index_search(search_fn, project_id: str, repo_name: str, query: str, limit: int) -> list:
    """The ILIKE index fallback over the query's literals (merged, deduped)."""
    _p, _i, lits = normalize(query)
    seen: set = set()
    out: list = []
    for lit in lits or ([query] if not _META.search(query or "") else []):
        for m in search_fn(project_id, repo_name, lit, limit=limit) or []:
            key = (m.get("file"), m.get("line"))
            if key not in seen:
                seen.add(key)
                out.append(m)
            if len(out) >= limit:
                return out
    return out
