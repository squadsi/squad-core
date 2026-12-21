"""v2/orchestration/pr_criteria_msa — the PR body's acceptance criteria / business-rule rows re-rendered in MSA.

sq-e2e-followalong r8 (acmeapp#135, owner approved 2026-11-18): the criteria were written ONCE, at spec
time (10:30), and every journey rerun left them as they were — «تظهر في صفحة الشكر بالفانل زر …» (colloquial, and a
verb that does not agree with its subject) in «Acceptance criteria — delivery status» and the Evidence table, and the
per-step «**Acceptance criteria**» lists («BR-1: the funnel thank-you page always shows …») in English for an Arabic
reader. On every journey run the three lists are rendered again in Modern Standard Arabic (one model call per PR, only
when they changed since the last render): code spans, BR ids, identifiers, URLs and quoted UI labels stay verbatim; a
line that fails that check keeps its text (with the deterministic MSA term fix-ups). The owner's quoted request
(«## Original request», the «> **Spec:**» line) is never touched. (default on). Never raises.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.pr_criteria_msa")

_OFF = ("0", "off", "false", "no")
_PR_URL = re.compile(r"github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)")
_MARK = re.compile(r"\n?<!-- sq:criteria-msa:([0-9a-f]{12}) -->")
# an Arabic PR carries these headings in MSA — either form is the anchor
_AC_HEAD = re.compile(r"^\*\*(?:Acceptance criteria|معايير القبول)\*\*\s*$")
_DS_HEAD = re.compile(r"^## (?:Acceptance criteria — delivery status|معايير القبول — حالة التسليم)\s*$")
_EV_HEAD = re.compile(r"^\|\s*#\s*\|\s*(?:Criterion|المعيار)\s*\|\s*(?:Status|الحالة)\s*\|\s*$")
_BULLET = re.compile(r"^(\s*[-*] (?:\[[ xX]\] )?)(\S.*)$")
_EV_ROW = re.compile(r"^(\|\s*\d+\s*\|\s*)(.+?)(\s*\|\s*[A-Z_]+\s*\|)\s*$")
_AR = re.compile(r"[\u0600-\u06FF]")
_SPAN = re.compile(r"\x60[^\x60\n]+\x60")
_KEEP = re.compile(r"\bBR-\d+\b|https?://\S+|\b[A-Za-z_]\w*(?:\.\w+)+(?:\(\))?|\b[a-z]+[A-Z]\w*(?:\(\))?|\b[A-Z][A-Z0-9]*_[A-Z0-9_]+\b")
_QUOTED = re.compile(r"«([^»]{2,60})»|'([^'\n]{2,60})'|\"([^\"\n]{2,60})\"")
# deterministic fall-back for the colloquial forms the generic fix-ups do not reach (prefixed «فانل»)
_PREFIXED = ((re.compile(r"(?<![\u0600-\u06FF])بالفانل(?![\u0600-\u06FF])"), "في القمع"),
             (re.compile(r"(?<![\u0600-\u06FF])للفانل(?![\u0600-\u06FF])"), "للقمع"),
             (re.compile(r"(?<![\u0600-\u06FF])والفانل(?![\u0600-\u06FF])"), "والقمع"))

SYSTEM = """You edit the acceptance-criteria lines of a software pull request for an Arabic reader.
Rewrite EACH numbered line as Modern Standard Arabic (فصحى) product text:
- an English line: translate it into MSA;
- an Arabic line in a dialect, with a dialect word (e.g. «فانل» → «قمع», «زيد» → «أضف», «بيودّي» → «يوجّه») or with a grammar error (e.g. a verb that does not agree with its subject: «تظهر … زر» → «يظهر … زرّ»): rewrite it in correct MSA;
- a line that is already correct MSA: return it unchanged.
Keep EXACTLY as written: text inside backticks, ids such as BR-1, file names and paths, code identifiers (camelCase, dotted.names(), CONSTANT_KEYS), URLs, and the product's own UI labels in quotes (e.g. «رجوع للأكاديمية», 'متابعة' — keep the label text; you may use «» quotes). Keep the meaning; add nothing. No dialect, no transliterated English words in prose.
Answer JSON only: {"lines": ["<line 1>", "<line 2>", ...]} — the same number of lines, in the same order, without the numbers."""


def enabled() -> bool:
    try:
        return True
    except Exception as e:  # noqa: BLE001 — flag store down -> default on
        _log.debug("pr_criteria_msa.flag_failed", error=type(e).__name__)
        return True


def criteria_lines(body: str) -> list:
    """PURE. [(line index, prefix, text, suffix)] of the criteria lines: the bullets under each «**Acceptance criteria**»
    and under «## Acceptance criteria — delivery status», and the rows of the Evidence «| # | Criterion | Status |»
    table. Nothing from «## Original request» or the «> **Spec:**» quote."""
    out: list = []
    mode = ""
    for i, ln in enumerate(str(body or "").split("\n")):
        if ln.startswith("#"):
            mode = "ds" if _DS_HEAD.match(ln) else ""
            continue
        if _AC_HEAD.match(ln):
            mode = "ac"
            continue
        if _EV_HEAD.match(ln):
            mode = "ev"
            continue
        if not mode:
            continue
        if mode in ("ac", "ds"):
            m = _BULLET.match(ln)
            if m:
                out.append((i, m.group(1), m.group(2), ""))
            elif ln.strip() and not ln.startswith("<!--"):
                mode = ""
        else:
            m = _EV_ROW.match(ln)
            if m:
                out.append((i, m.group(1), m.group(2), m.group(3)))
            elif not ln.startswith("|---"):
                mode = ""
    return out


def _keep(src: str) -> list:
    keep = _SPAN.findall(src)
    rest = _SPAN.sub(" ", src)
    keep += _KEEP.findall(rest)
    for m in _QUOTED.finditer(rest):
        q = next(g for g in m.groups() if g)
        if _AR.search(q):          # a quoted Arabic UI label: its text must survive
            keep.append(q)
    return keep


def check(src: str, out: str, table: bool = False) -> bool:
    """PURE. out keeps every verbatim piece of src, is Arabic, is one line (and has no "|" in a table cell)."""
    if not out or not _AR.search(out) or "\n" in out or (table and "|" in out.replace("\\|", "")):
        return False
    return all(k in out for k in _keep(src))


def fixups(s: str) -> str:
    """PURE-ish. The deterministic MSA term fix-ups (outside code)."""
    parts = str(s or "").split("\x60")
    for i in range(0, len(parts), 2):
        for rx, ar in _PREFIXED:
            parts[i] = rx.sub(ar, parts[i])
    s = "\x60".join(parts)
    try:
        from v2 import pr_text_verbatim as _pvt  # noqa: PLC0415
        return _pvt.msa_terms(s) if _AR.search(s) else s
    except Exception as e:  # noqa: BLE001
        _log.debug("pr_criteria_msa.fixups_failed", error=type(e).__name__)
        return s


def _digest(body: str) -> str:
    lines = str(body or "").split("\n")
    return hashlib.sha256("\n".join(lines[i] for i, *_ in criteria_lines(body)).encode()).hexdigest()[:12]


def _default_llm(system: str, user: str) -> str:
    from claude_runner import _get_litellm_model, model_out_limit, quick_llm  # noqa: PLC0415
    model, _ = _get_litellm_model("metadata")
    return quick_llm(messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
                     task_type="metadata", max_tokens=model_out_limit(model))


def _parse(raw: str, n: int) -> list:
    try:
        m = re.search(r"\{.*\}", str(raw or ""), re.S)
        got = json.loads(m.group(0)).get("lines") if m else None
        if isinstance(got, list) and len(got) == n:
            return [re.sub(r"^\s*\d+[.)]\s+", "", str(x or "")).strip() for x in got]
    except (ValueError, AttributeError) as e:
        _log.debug("pr_criteria_msa.parse_failed", error=type(e).__name__)
    return []


def render(body: str, lang: str, *, llm: Optional[Callable] = None) -> tuple:
    """(new body, stats). The criteria lines in MSA for an Arabic reader; body unchanged for any other language, when
    there are none, or when they are the ones this module rendered last time (hidden digest marker). Never raises."""
    stats = {"lines": 0, "rewritten": 0, "kept": 0, "skipped": ""}
    try:
        body = str(body or "")
        if not str(lang or "").lower().startswith("ar"):
            stats["skipped"] = "lang"
            return body, stats
        items = criteria_lines(body)
        stats["lines"] = len(items)
        if not items:
            stats["skipped"] = "none"
            return body, stats
        mk = _MARK.search(body)
        if mk and mk.group(1) == _digest(_MARK.sub("", body)):
            stats["skipped"] = "unchanged"
            return body, stats
        user = "\n".join(f"{n}. {t}" for n, (_i, _p, t, _s) in enumerate(items, 1))
        got = _parse((llm or _default_llm)(SYSTEM, user), len(items))
        lines = _MARK.sub("", body).split("\n")
        for k, (i, pre, src, suf) in enumerate(items):
            new = fixups(got[k]) if got else ""
            if new and check(src, new, table=bool(suf)):
                stats["rewritten"] += new != src
            else:
                new = fixups(src)
                stats["kept"] += 1
            lines[i] = pre + new + suf
        out = "\n".join(lines).rstrip("\n")
        return out + f"\n<!-- sq:criteria-msa:{_digest(out)} -->", stats
    except Exception as e:  # noqa: BLE001
        _log.warning("pr_criteria_msa.render_failed", error=type(e).__name__)
        return str(body or ""), stats


async def refresh_for_prs(spec_id: str, prs: list, lang: str, *, llm: Optional[Callable] = None, http: Any = None,
                          hdr_for: Optional[Callable] = None) -> int:
    """Re-render the criteria lines of every open PR of the journey run. Returns how many bodies changed. Never
    raises."""
    if not enabled() or not str(lang or "").lower().startswith("ar"):
        return 0
    n = 0
    try:
        import httpx  # noqa: PLC0415
        http = http or httpx
        if hdr_for is None:
            from v2.orchestration.pr_ready_gate import _gh as hdr_for  # noqa: PLC0415
    except Exception as e:  # noqa: BLE001
        _log.warning("pr_criteria_msa.refresh_failed", error=type(e).__name__)
        return 0
    for p in prs or []:
        url = str((p or {}).get("url") if isinstance(p, dict) else p or "")
        m = _PR_URL.search(url)
        if not m:
            continue
        try:
            hdr = hdr_for(m.group(1))
            if not hdr:
                continue
            u = f"https://api.github.com/repos/{m.group(1)}/pulls/{m.group(2)}"
            pr = (await asyncio.to_thread(lambda: http.get(u, headers=hdr, timeout=20).json())) or {}
            if pr.get("merged") or pr.get("state") == "closed":
                continue
            new, st = await asyncio.to_thread(render, str(pr.get("body") or ""), lang, llm=llm)
            # re-read just before writing: another writer (journey / visual / hold section) may have patched it
            cur = str(((await asyncio.to_thread(lambda: http.get(u, headers=hdr, timeout=20).json())) or {}).get("body")
                      or "")
            if cur != str(pr.get("body") or ""):
                new, st = await asyncio.to_thread(render, cur, lang, llm=llm)
            from v2 import pr_chrome_lang as _pcl  # noqa: PLC0415 — pr-chrome-lang
            new = _pcl.for_write(new, lang, pr_url=url)   # + pr-body-v2
            if new != cur:
                await asyncio.to_thread(lambda: http.patch(u, headers=hdr, json={"body": new}, timeout=20))
                n += 1
            _log.info("pr_criteria_msa.refreshed", pr=f"{m.group(1)}#{m.group(2)}", changed=new != cur, **st)
        except Exception as e:  # noqa: BLE001
            _log.warning("pr_criteria_msa.refresh_failed", pr=url[-60:], error=type(e).__name__)
    return n


__all__ = ["SYSTEM", "enabled", "criteria_lines", "check", "fixups", "render", "refresh_for_prs"]
