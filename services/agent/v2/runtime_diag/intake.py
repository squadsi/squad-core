"""v2/runtime_diag/intake.py — what the customer's words give the runtime diagnoser.

  ui_symptoms(text)      front-end runtime symptom phrases (Phase 8A list + UI ones)
  url_paths(texts)       page paths from pasted URLs / paths (Slack <url|label> aware)
  quoted_texts(texts)    texts the customer quoted («…», "…") — used to find the
                         component that shows them when no URL was given
  evidence(texts)        what the customer ALREADY gave across the whole request
                         series: page URLs, screenshot, steps, HAR (repro loop
                         2026-11-03: never ask for an item already provided)
  ask_key(text)          an engine ask line → url | screenshot | har | steps | record_id | other
"""
from __future__ import annotations

import html
import os
import re
from urllib.parse import urlsplit

from observability.logging import get_logger  # noqa: E402

_log = get_logger("squadcode.runtime_diag.intake")

_UI_EXTRA = ("فاضية", "فارغة", "ما بيتحدث", "ما بيتحدّث", "لا يتحدث", "ما عم يتحدث", "شاشة بيضاء", "صفحة بيضاء",
             "blank page", "white screen", "spinner", "stuck on loading", "never loads", "empty page")


def ui_symptoms(text: str) -> list:
    hits = []
    try:
        from v2.text_sim import symptom_hits  # noqa: PLC0415
        hits = list(symptom_hits(text))
    except Exception:  # noqa: BLE001
        _log.debug("runtime_diag.swallowed", where="intake.py:22")
        hits = []
    low = (text or "").lower()
    for w in _UI_EXTRA:
        if w.lower() in low and w not in hits:
            hits.append(w)
    return hits[:8]


_URL = re.compile(r"https?://[^\s<>|\"'\x60]+")
_PATH = re.compile(r"(?<![\w/.])/[a-z0-9_\-]+(?:/[a-z0-9_\-:{}]+)+/?", re.I)


_NOT_A_PAGE = re.compile(r"https?://(?:[\w-]+\.)*(?:github\.com|githubusercontent\.com|gitlab\.com|bitbucket\.org|"
                         r"slack\.com)(?:[/:?#]|$)", re.I)


def _own_hosts() -> set:
    """Hosts of this Squad instance (APP_URL / PORTAL_URL / BASE_URL when set): its own links are not a page."""
    out = set()
    for k in ("APP_URL", "PORTAL_URL", "BASE_URL"):
        v = (os.getenv(k) or "").strip()
        if v:
            host = urlsplit(v if "://" in v else "https://" + v).netloc.lower()
            if host:
                out.add(host)
    return out


def url_paths(texts: list) -> list:
    out = []
    own = _own_hosts()
    for t in texts or []:
        t = html.unescape(str(t or ""))
        for u in _URL.findall(t):
            if _NOT_A_PAGE.match(u) or urlsplit(u).netloc.lower() in own:   # PR / repo / chat / Squad's own links
                continue
            p = re.sub(r"^https?://[^/]+", "", u).split("#", 1)[0].rstrip(".,;)>")
            if p and p != "/" and p not in out:
                out.append(p)
        for p in _PATH.findall(_URL.sub(" ", t)):
            p = p.rstrip("/")
            if p not in out and not re.search(r"\.(ts|js|cs|html|png|jpg)$", p):
                out.append(p)
    return out[:8]


def quoted_texts(texts: list) -> list:
    out = []
    for t in texts or []:
        for m in re.finditer(r"«([^»]{3,80})»|\u201c([^\u201d]{3,80})\u201d|\"([^\"]{3,80})\"", str(t or "")):
            q = (m.group(1) or m.group(2) or m.group(3)).strip()
            if q and q not in out:
                out.append(q)
    return out[:8]


_SHOT = re.compile(r"(files\.slack\.com|\.(?:png|jpe?g|gif|webp|heic)\b|screenshot|screen shot|سكرين|سكرين ?شوت|"
                   r"لقطة شاشة|صورة (?:الشاشة|للصفحة|الصفحة)|\[(?:image|صورة|file)[^\]]*\]|<image)", re.I)
_HAR = re.compile(r"(\.har\b|\bhar (?:file|export)\b|ملف har|\"(?:log|entries)\"\s*:|"
                  r"\bstatus(?:code)?\s*[:=]\s*\d{3}\b.*\bresponse\b)", re.I | re.S)
_STEPS = re.compile(r"(خطوات|steps to reproduce|\bsteps\s*:|بفتح|افتح[^\n]{0,80}(?:ثم|وبعدين|بعدين)|"
                    r"اضغط[^\n]{0,80}(?:ثم|وبعدين|بعدين)|\bclick\b[^\n]{0,80}\bthen\b|\bopen\b[^\n]{0,80}\bthen\b)", re.I)
EVIDENCE_KEYS = ("url", "screenshot", "steps", "har")


def evidence(texts: list) -> dict:
    """PURE. {"url": [paths], "screenshot": bool, "steps": bool, "har": bool} over every
    text of the request series (current message, earlier messages, clarification
    answers, prior attempts)."""
    joined = " \n".join(html.unescape(str(t or "")) for t in texts or [])
    return {"url": url_paths(texts), "screenshot": bool(_SHOT.search(joined)),
            "steps": bool(_STEPS.search(joined)), "har": bool(_HAR.search(joined))}


def provided(ev: dict) -> list:
    """PURE. The evidence keys the customer already gave."""
    ev = ev or {}
    return [k for k in EVIDENCE_KEYS if (ev.get(k) if k != "url" else bool(ev.get("url")))]


def merge(ev: dict, prior: dict) -> dict:
    """PURE. Evidence of this message ∪ evidence remembered from earlier runs of the series."""
    ev, prior = dict(ev or {}), prior or {}
    urls = list(ev.get("url") or [])
    for u in prior.get("url") or []:
        if u not in urls:
            urls.append(u)
    ev["url"] = urls[:8]
    for k in ("screenshot", "steps", "har"):
        ev[k] = bool(ev.get(k) or prior.get(k))
    return ev


def evidence_sig(ev: dict) -> str:
    """PURE. Stable signature — a new URL / screenshot / HAR / steps = new evidence."""
    ev = ev or {}
    return "|".join([",".join(sorted(ev.get("url") or []))] + [k for k in ("screenshot", "steps", "har") if ev.get(k)])


def ask_key(text: str) -> str:
    """PURE. Engine ask line → evidence key."""
    al = (text or "").lower()
    if "url" in al or "رابط" in al:
        return "url"
    if "har" in al or "response" in al or "network" in al:
        return "har"
    if "screenshot" in al or "لقطة" in al:
        return "screenshot"
    if "steps" in al or "خطوات" in al:
        return "steps"
    if "record id" in al or "رقم السجل" in al:
        return "record_id"
    return "other"


_PROOF_FIRST = re.compile(r"(اثبت|أثبت|اثبتلي|أثبتلي|بدي دليل|بدنا دليل|قبل ما ت(?:عدل|عدّل|غير|غيّر)|لا تعدل|"
                          r"prove (?:it|the cause)|proof first|reproduce (?:it )?first|before (?:you )?chang)", re.I)


def proof_first(texts: list) -> bool:
    """PURE. The owner explicitly asked for a proven cause before any change."""
    return any(_PROOF_FIRST.search(str(t or "")) for t in texts or [])


__all__ = ["ui_symptoms", "url_paths", "quoted_texts", "evidence", "provided", "merge", "evidence_sig",
           "ask_key", "proof_first", "EVIDENCE_KEYS"]
