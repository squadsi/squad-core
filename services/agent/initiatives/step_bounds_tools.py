"""initiatives/step_bounds_tools.py — B4: a step's PR adds a tool / check that is ANOTHER
planned step's deliverable (2026-11-02, owner, "1 + B" on acmev1 PR #77).

PR #77 (es114 «Rehearse the migration … with a rollback script and page-open check») added
tools/FunnelPagesCheck/* — while es115 «Add a Main App acceptance check that opens every
migrated funnel page» is a separate planned step whose whole deliverable is that check. The
endpoint-overlap rule (step_bounds.check_changes) never looked at tools/scripts.

tools_in(changes): files the PR ADDS under a tool-ish folder (tools/, scripts/, cmd/,
checks/, smoke/, e2e/, …) grouped by their tool folder (tools/FunnelPagesCheck/*) or file
stem (scripts/check_pages.py). A sibling step whose TITLE names a tool / check (check, tool,
script, smoke, acceptance, verify, validator, crawler, probe …) owns it when its title
shares ≥ 2 words with the tool's name and more than this step's own title does (a tie goes
to the sibling when this step's title is compound — «X with Y and Z»). The violation is a
check 'other_step' (+ event bounds_elsewhere on the sibling, step_bounds.on_finished).
PURE.
"""
from __future__ import annotations

import re

_TOOL_DIR_RX = re.compile(r"^(?:[^/]+/)?(tools|scripts|cmd|checks|smoke|e2e|utilities|utils|"
                          r"tests?/(?:e2e|smoke|acceptance))/", re.I)
_TOOL_WORD_RX = re.compile(r"\b(check|checks|checker|tool|tools|script|scripts|smoke|acceptance|"
                           r"verif\w*|validat\w*|crawler|probe|harness|e2e)\b|فحص|أداة|سكربت",
                           re.I)
_COMPOUND_RX = re.compile(r"\s(with|and|plus|\+)\s|،|\sو", re.I)
_DOC_RX = re.compile(r"\.(md|txt|rst)$|(^|/)README", re.I)
_WEAK = {"add", "the", "and", "with", "every", "all", "new", "for", "that", "run", "script",
         "tool", "tools", "scripts", "src", "test", "tests", "program", "main", "readme",
         "project", "csproj", "index", "util", "utils"}


def _tok(text: str) -> set:
    from initiatives.step_bounds import tokens  # noqa: PLC0415
    return {t for t in tokens(text) if t not in _WEAK}


def tools_in(changes: list) -> list:
    """PURE. [{label, files, tokens}] — tools the PR ADDS (docs alone are not a tool)."""
    groups: dict = {}
    for c in changes or []:
        f = str(c.get("filename") or "")
        if str(c.get("status") or "") != "added" or _DOC_RX.search(f):
            continue
        m = _TOOL_DIR_RX.match(f)
        if not m:
            continue
        rest = f[m.end():]
        parts = rest.split("/")
        label = parts[0] if len(parts) > 1 else re.sub(r"\.[^.]+$", "", parts[0])
        if not label:
            continue
        g = groups.setdefault(label, {"label": label, "files": []})
        g["files"].append(f)
    out = []
    for g in groups.values():
        g["tokens"] = sorted(_tok(g["label"]))
        if g["tokens"]:
            out.append(g)
    return out


def owner_of(tool: dict, es: dict, others: list) -> tuple:
    """PURE. (sibling step, score) when a sibling's title names this tool; (None, 0)."""
    tt = set(tool.get("tokens") or [])
    own = len(tt & _tok(str(es.get("title") or "")))
    best, score = None, 0
    for s in others or []:
        title = str(s.get("title") or "")
        if not _TOOL_WORD_RX.search(title):
            continue
        sc = len(tt & _tok(title))
        if sc > score:
            best, score = s, sc
    if best is None or score < 2:
        return None, 0
    if score > own or (score == own and _COMPOUND_RX.search(str(es.get("title") or ""))):
        return best, score
    return None, 0


def violations(es: dict, changes: list, others: list, pr_url: str = "") -> list:
    """PURE. One 'other_step' violation per tool that is a sibling's deliverable."""
    out = []
    for t in tools_in(changes):
        other, _sc = owner_of(t, es, others)
        if other is None:
            continue
        where = t["files"][0].rsplit("/", 1)[0] if "/" in t["files"][0] else t["files"][0]
        out.append({"check": "other_step", "pr": pr_url, "other": int(other.get("id") or 0),
                    "other_title": other.get("title"), "endpoint": t["label"], "tool": t["label"],
                    "en": f"adds the tool {t['label']} ({where}) — that is the deliverable of "
                          f"step «{other.get('title')}»; reference it instead of building it here",
                    "ar": f"زادت الأداة {t['label']} ({where}) — هاد شغل الخطوة «{other.get('title')}»؛ "
                          "لازم تشير إلها بدل ما تبنيها هون"})
    return out
