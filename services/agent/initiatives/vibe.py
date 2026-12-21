"""initiatives/vibe.py — the workspace's own guidance (vibe files) for the
project flow (owner request 2026-10-26: Squad must understand the existing
architecture before it recommends one).

Sources (routers/vibe_files.py, read through workspace.store):
  workspace level  REASONING.md (priority), CLAUDE.md, AGENTS.md, SKILLS.md, MEMORY.md
  project level    CLAUDE.md, AGENTS.md of the project's TARGET repos, then of its
                   read-only CONTEXT repos
Every file is split into markdown sections; sections are ranked by source
priority (REASONING.md first) and relevance to the purpose (architecture terms
+ the caller's query), then packed into a token budget
(SQ_PROJECTS_VIBE_TOKENS, default 2500; ~4 chars per token). Each section is
labelled so the model can cite it: [vibe: workspace/REASONING.md § Data access].

pack() is PURE (unit-tested). block() reads; never raises ('' on error).
"""
from __future__ import annotations

import os
import re
import time
from typing import Optional

from observability.logging import get_logger

log = get_logger(__name__)

WORKSPACE_FILES = (("REASONING.md", 5.0), ("CLAUDE.md", 3.0), ("AGENTS.md", 3.0),
                   ("SKILLS.md", 1.5), ("MEMORY.md", 1.5))
PROJECT_FILES = ("CLAUDE.md", "AGENTS.md")
_TARGET_W, _CONTEXT_W = 2.5, 2.0
_SECTION_CHARS = 1500
_CACHE_TTL_S = 300
_cache: dict = {}

ARCH_TERMS = ("architecture", "stack", "language", "framework", "database", "db", "sql",
              "server", "auth", "login", "token", "api", "endpoint", "integration", "hosting",
              "deploy", "service", "backend", "frontend", "module", "convention", "rule",
              "must", "never", "always", "data", "access")

CITE_RULE = ("Cite the WORKSPACE GUIDANCE you rely on as [vibe: <file> § <section>]; "
             "REASONING.md has priority over the other guidance files.")


def token_cap(default: int = 2500) -> int:
    try:
        return max(200, min(20000, int(os.getenv("SQ_PROJECTS_VIBE_TOKENS", str(default))
                                       or default)))
    except ValueError:
        log.warning("vibe_token_cap_invalid", raw=str(os.getenv("SQ_PROJECTS_VIBE_TOKENS"))[:20])
        return default


def sections(text: str) -> list:
    """[(heading, body)] split at markdown headings. PURE."""
    out: list = []
    head, buf = "intro", []
    for line in (text or "").splitlines():
        m = re.match(r"^\s{0,3}#{1,4}\s+(.+?)\s*#*\s*$", line)
        if m:
            if "".join(buf).strip():
                out.append((head, "\n".join(buf).strip()))
            head, buf = m.group(1).strip()[:80], []
        else:
            buf.append(line)
    if "".join(buf).strip():
        out.append((head, "\n".join(buf).strip()))
    return out


def _words(s: str) -> set:
    return {w for w in re.findall(r"[a-z0-9#.+]+", (s or "").lower()) if len(w) > 1}


def pack(files: list, *, query: str = "", cap_tokens: int = 2500) -> dict:
    """PURE. files = [(label, weight, text)] → {block, cites}. Higher weight
    first (REASONING.md), then relevance to the query + architecture terms."""
    q = _words(query) | set(ARCH_TERMS)
    cands = []
    for label, weight, text in files:
        for i, (head, body) in enumerate(sections(text)):
            rel = len(q & _words(head + " " + body[:3000]))
            score = weight * 10 + min(rel, 30) - i * 0.01
            cands.append((score, label, head, body))
    cands.sort(key=lambda c: -c[0])
    budget = cap_tokens * 4
    parts, cites = [], []
    for _s, label, head, body in cands:
        piece = f"[vibe: {label} § {head}]\n{body[:_SECTION_CHARS]}"
        if len(piece) > budget:
            if budget < 300:
                break
            piece = piece[:budget]
        parts.append(piece)
        cites.append(f"{label} § {head}")
        budget -= len(piece) + 2
        if budget <= 0:
            break
    return {"block": "\n\n".join(parts), "cites": cites}


def _read(tenant_id: str, scope: str, scope_id: str, fname: str) -> str:
    key = (tenant_id, scope, scope_id, fname)
    hit = _cache.get(key)
    if hit and hit[0] > time.time():
        return hit[1]
    text = ""
    try:
        from workspace.store import file_exists, read_file  # noqa: PLC0415
        if file_exists(tenant_id, scope, scope_id, fname):
            text = read_file(tenant_id, scope, scope_id, fname) or ""
    except Exception as e:
        log.debug("vibe_read_failed", scope=scope, fname=fname, error=str(e)[:160])
    _cache[key] = (time.time() + _CACHE_TTL_S, text)
    return text


def sources(tenant_id: str, initiative_id: str) -> list:
    """[(label, weight, text)] for the project. Never raises."""
    out: list = []
    try:
        from initiatives import store  # noqa: PLC0415
        repos = {r["project_id"]: r for r in store.tenant_repos(tenant_id)}
        linked = store.initiative_repos(tenant_id, initiative_id, role=None) or []
        targets = [r["project_id"] for r in linked if (r.get("role") or "target") == "target"]
        context = [r["project_id"] for r in linked if r.get("role") == "context"]
        wids = []
        for pid in (targets + context) or list(repos):
            wid = (repos.get(pid) or {}).get("workspace_id")
            if wid and wid not in wids:
                wids.append(wid)
        for wid in wids[:2]:
            for fname, w in WORKSPACE_FILES:
                text = _read(tenant_id, "workspace", wid, fname)
                if text.strip():
                    out.append((f"workspace/{fname}", w, text))
        for pids, w in ((targets, _TARGET_W), (context, _CONTEXT_W)):
            for pid in pids[:6]:
                name = (repos.get(pid) or {}).get("name") or pid
                for fname in PROJECT_FILES:
                    text = _read(tenant_id, "project", pid, fname)
                    if text.strip():
                        out.append((f"{name}/{fname}", w, text))
    except Exception as e:
        log.warning("vibe_sources_failed", initiative_id=initiative_id, error=str(e)[:200])
    return out


def block(tenant_id: str, initiative_id: str, *, query: str = "",
          cap_tokens: Optional[int] = None) -> dict:
    """{block, cites} — '' when the workspace has no vibe files. Never raises."""
    try:
        res = pack(sources(tenant_id, initiative_id), query=query,
                   cap_tokens=cap_tokens or token_cap())
        log.info("vibe_block", tenant_id=tenant_id, initiative_id=initiative_id,
                 sections=len(res["cites"]), chars=len(res["block"]))
        return res
    except Exception as e:
        log.warning("vibe_block_failed", initiative_id=initiative_id, error=str(e)[:200])
        return {"block": "", "cites": []}


def prompt_section(res: dict) -> str:
    if not (res or {}).get("block"):
        return ""
    return ("WORKSPACE GUIDANCE (the customer's own vibe files — follow them; " + CITE_RULE
            + "):\n" + res["block"])


def cites_line(res: dict, n: int = 4) -> str:
    return "; ".join((res or {}).get("cites", [])[:n])


__all__ = ["block", "pack", "sections", "sources", "prompt_section", "cites_line",
           "CITE_RULE", "token_cap"]
