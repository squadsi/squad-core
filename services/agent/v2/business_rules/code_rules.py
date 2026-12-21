"""Existing business rules found in CODE (Squad fix C, 2026-11-17) - PURE.

The rules the product already enforces: validator / publish-rule error codes with their messages, framework
validation (FluentValidation RuleFor, DataAnnotations), and database constraints (EF IsUnique /
HasCheckConstraint, Prisma @unique / @@unique, SQL CHECK / UNIQUE). Input is (path, text) pairs - files of a
local checkout, or the code-index snippets of the feature's classes / methods on prod - so the same extractor
serves both.

  extract(sources, terms)  -> [{"code", "text", "where", "kind"}]  (deduped, relevant first, capped)

A rule found here is something the change must KEEP (and may extend). It is never invented: every entry
points at the file it came from.
"""
from __future__ import annotations

import re
from typing import Any, Iterable

MAX_RULES = 30
_SKIP_PATH = re.compile(r"(^|/)(tests?|__tests__|specs?|e2e|node_modules|dist|bin|obj|wwwroot)(/|$)|\.spec\.|\.test\."
                        r"|Tests?\.cs$|\.Designer\.cs$|ModelSnapshot\.cs$|(^|/)i18n/|\.min\.js$", re.I)
_HOLDER = re.compile(r"valid|rule|polic|publish|guard|constraint|check|specification|ladder|enforc|limit|"
                     r"configuration|datacontext|dbcontext|schema\.prisma|\.sql$|handler|service", re.I)
# rule = "code"  /  issueType = "code"  /  Rule: 'code'
_RULE_ASSIGN = re.compile(r"""\b(?:rule|issueType|errorCode|code|reason)\s*[:=]\s*["']([a-z][a-z0-9]*(?:_[a-z0-9]+){1,7})["']""")
_MSG = re.compile(r"""\b(?:message|msg|detail|description|text|hint)\s*[:=]\s*\$?@?["'\x60]([^"'\x60]{8,220})["'\x60]""", re.I)
_THROW_CODE = re.compile(r"""\b(?:throw new \w*(?:Exception|Error)|Fail|BadRequest|Conflict|UnprocessableEntity|"""
                         r"""ValidationProblem|Problem)\s*\(\s*\$?["'\x60]([^"'\x60]{6,200})["'\x60]""")
_RULEFOR = re.compile(r"RuleFor\(\s*\w+\s*=>\s*\w+\.(\w+)\s*\)((?:\s*\.\w+\([^;]{0,120}?\))+)")
_ANNOT = re.compile(r"\[(Required|Range\([^\]]{1,60}\)|MaxLength\(\d+\)|MinLength\(\d+\)|StringLength\(\d+[^\]]*\)|"
                    r"EmailAddress|Url)\]\s*(?:\[[^\]]*\]\s*)*public\s+[\w<>\[\]?,. ]+?\s+(\w+)\s*\{")
_EF_UNIQUE = re.compile(r"HasIndex\(\s*\w+\s*=>\s*(?:new\s*\{\s*([^}]+)\}|\w+\.(\w+))\s*\)[^;]{0,80}?\.IsUnique\(\s*\)")
_EF_CHECK = re.compile(r"""HasCheckConstraint\(\s*["']([^"']+)["']\s*,\s*["']([^"']+)["']""")
_PRISMA_UNIQUE = re.compile(r"@@unique\(\[([^\]]+)\]|^\s*(\w+)\s+\w+[^\n]*@unique", re.M)
_SQL = re.compile(r"\b(CHECK\s*\(([^;]{3,160}?)\)|UNIQUE\s*\(([^)]{1,120})\))", re.I)
_CONST_CODE = re.compile(r"""\bconst\s+string\s+(\w+)\s*=\s*["']([a-z][a-z0-9]*(?:_[a-z0-9]+){1,7})["']""")
_CONST_FILE = re.compile(r"valid|rule|ladder|polic|error|issue|guard|constraint", re.I)
_TS_THROW = re.compile(r"""throw new (?:BadRequest|Conflict|Forbidden|UnprocessableEntity|Http)?(?:Exception|Error)\(\s*["'\x60]([^"'\x60]{8,200})["'\x60]""")


def _human(code: str) -> str:
    return code.replace("_", " ").strip().capitalize()


def _rel(path: str) -> str:
    return str(path or "").replace("\\", "/").lstrip("./")


def _short(path: str) -> str:
    p = _rel(path).split("/")
    return "/".join(p[-3:]) if len(p) > 3 else "/".join(p)


def _clean(s: str) -> str:
    return re.sub(r"\{[^}]*\}", "…", re.sub(r"\s+", " ", str(s or ""))).strip(" .")[:200]


def from_text(path: str, text: str) -> list:
    """PURE. The rules one file / snippet states."""
    out: list = []
    p = _rel(path)
    if not text or _SKIP_PATH.search(p):
        return out
    lines = str(text).splitlines()
    for i, ln in enumerate(lines):
        for m in _RULE_ASSIGN.finditer(ln):
            code = m.group(1)
            if code in ("not_found", "validation_failed", "published", "paused", "ok", "error"):
                continue
            after = " ".join([ln[m.end():]] + lines[i + 1:i + 4])
            nxt = _RULE_ASSIGN.search(after)
            mm = _MSG.search(after[:nxt.start()] if nxt else after) or _MSG.search(" ".join(lines[max(0, i - 2):i]))
            out.append({"code": code, "text": _clean(mm.group(1)) if mm else _human(code), "where": p,
                        "kind": "validator"})
        for m in _THROW_CODE.finditer(ln):
            msg = m.group(1)
            if re.fullmatch(r"[a-z][a-z0-9]*(?:_[a-z0-9]+){1,7}", msg):
                out.append({"code": msg, "text": _human(msg), "where": p, "kind": "validator"})
            elif len(msg.split()) >= 3 and not re.search(r"not found|unauthori[sz]ed|internal", msg, re.I):
                out.append({"code": "", "text": _clean(msg), "where": p, "kind": "validator"})
        for m in _TS_THROW.finditer(ln):
            if len(m.group(1).split()) >= 3:
                out.append({"code": "", "text": _clean(m.group(1)), "where": p, "kind": "validator"})
    body = str(text)
    if _CONST_FILE.search(p):
        for m in _CONST_CODE.finditer(body):
            out.append({"code": m.group(2), "text": _human(m.group(2)), "where": p, "kind": "validator"})
    for m in _RULEFOR.finditer(body):
        chk = re.sub(r"\s+", "", m.group(2))[:120]
        out.append({"code": "", "text": f"{m.group(1)} {chk.lstrip('.')}", "where": p, "kind": "validation"})
    for m in _ANNOT.finditer(body):
        out.append({"code": "", "text": f"{m.group(2)}: [{m.group(1)}]", "where": p, "kind": "validation"})
    for m in _EF_UNIQUE.finditer(body):
        cols = m.group(1) or m.group(2) or ""
        cols = ", ".join(c.strip().split(".")[-1] for c in cols.split(",") if c.strip())
        out.append({"code": "", "text": f"unique ({cols})", "where": p, "kind": "db_constraint"})
    for m in _EF_CHECK.finditer(body):
        out.append({"code": m.group(1), "text": f"check {m.group(2)}", "where": p, "kind": "db_constraint"})
    if p.endswith(".prisma"):
        for m in _PRISMA_UNIQUE.finditer(body):
            out.append({"code": "", "text": f"unique ({(m.group(1) or m.group(2) or '').strip()})", "where": p,
                        "kind": "db_constraint"})
    if p.endswith(".sql"):
        for m in _SQL.finditer(body):
            out.append({"code": "", "text": _clean(m.group(1)), "where": p, "kind": "db_constraint"})
    return out


def _score(r: dict, terms: list) -> tuple:
    hay = (r["code"] + " " + r["text"] + " " + r["where"]).lower()
    hits = sum(1 for t in terms if t and t in hay)
    kind = {"validator": 0, "validation": 1, "db_constraint": 2}.get(r["kind"], 3)
    return (-hits, kind, r["where"], r["code"] or r["text"])


def extract(sources: Iterable, terms: Any = (), limit: int = MAX_RULES) -> list:
    """PURE. sources = [(path, text)]. Rules found in rule-holding files (validators, publish handlers, policies,
    DB configuration), deduped by code / text, most relevant to 'terms' first."""
    tl = [str(t).lower() for t in (terms or []) if t]
    seen: set = set()
    out: list = []
    for path, text in sources or []:
        if not _HOLDER.search(str(path or "")) and not re.search(r"\brule\s*=|RuleFor\(|IsUnique\(|@@?unique|"
                                                                 r"HasCheckConstraint", str(text or "")):
            continue
        for r in from_text(str(path or ""), str(text or "")):
            k = (r["code"] or r["text"].lower())
            if k in seen:
                continue
            seen.add(k)
            out.append(r)
    if tl:
        rel = [r for r in out if any(t in (r["code"] + " " + r["text"] + " " + r["where"]).lower() for t in tl)]
        out = rel or out
    return sorted(out, key=lambda r: _score(r, tl))[:max(0, int(limit))]


def render(rules: list) -> list:
    """PURE. One planner line per code rule."""
    return [f"{(r['code'] + ': ') if r.get('code') else ''}{r['text']} ({_short(r['where'])})" for r in rules or []]


__all__ = ["MAX_RULES", "extract", "from_text", "render"]
