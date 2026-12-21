"""v2/contracts/clear_verdict.py — the "Squad contracts" check always says something real
(sq-contracts-verify, owner 2026-11-24 08:51: «Squad's core job is to work without problems»).

What was wrong (prod, 7 days, both tenants): 58 of 63 Squad PRs carried a grey «Squad contracts —
Couldn't verify» check, every one of them "no calls to the project's other services found" — the PR
did not touch a single cross-repo call (39 of them called only external APIs), yet the check said
"not a pass; check manually". And when the joint PR-time gate later verified the request it only set
the commit status: the grey check run stayed on the head.

Rules:
  * the PR changed no cross-repo call (its PR scope is known, every changed source file is in a
    language the check reads, nothing it reads was unreadable) -> success «No cross-repo calls
    changed» (external services it calls are listed as out of scope);
  * a changed file in a language the check does not read (.go, .java, .php, .vue …) is named as
    the reason, never a silent pass;
  * a host on the tenant's own domain (its name is the GitHub org / a project name) is never
    treated as a third-party API;
  * a base URL that names no project by its URL but does by its setting name (V1_BASE_URL ->
    v1API) is tied to that project;
  * neutral only when Squad really cannot decide, with a title naming the call and a summary that
    lists every call and why, in the PR's language (Arabic MSA or English);
  * every verdict is also posted as the check run, so a later verdict replaces an earlier grey one.
Never raises.
"""
from __future__ import annotations

import re
from typing import Any, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.contracts.clear_verdict")

_UNREAD = {".go": "Go", ".java": "Java", ".kt": "Kotlin", ".kts": "Kotlin", ".php": "PHP", ".rb": "Ruby",
           ".rs": "Rust", ".swift": "Swift", ".scala": "Scala", ".ex": "Elixir",
           ".exs": "Elixir", ".vue": "Vue", ".svelte": "Svelte", ".astro": "Astro", ".fs": "F#",
           ".vb": "VB.NET", ".cshtml": "Razor", ".razor": "Razor"}


def enabled() -> bool:
    try:
        return True
    except Exception as e:  # noqa: BLE001 — a flag read never breaks the check
        _log.debug("clear_verdict.flag_failed", error=type(e).__name__)
        return True


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def own_names(repos: dict, names: Optional[dict] = None) -> set:
    """PURE. Normalized names that mark the tenant's own domain: GitHub orgs, repo and project names."""
    out: set = set()
    for k in (repos or {}):
        org, _, rn = str(k).partition("/")
        if rn and len(_norm(org)) >= 5:
            out.add("org:" + _norm(org))
        if len(_norm(rn or org)) >= 5:
            out.add(_norm(rn or org))
    for v in (names or {}).values():
        if len(_norm(v)) >= 5:
            out.add(_norm(v))
    return out


def own_host(host: str, own: set) -> bool:
    """PURE. api.acme.test with org Acme / app.example-academy.test with org Example-Academy."""
    from v2.contracts import route_targets as _tg  # noqa: PLC0415
    label = _norm((_tg.reg_domain(host or "") or "").split(".")[0])
    if len(label) < 5:
        return False
    for n in own or ():
        if n.startswith("org:"):     # the GitHub org is the brand: acme.test / example-academy.test
            o = n[4:]
            if o == label or o.startswith(label) or label.startswith(o):
                return True
        elif n == label:             # a project named like the domain
            return True
    return False


def unsupported_rows(focus: set, changed: Optional[dict]) -> list:
    """PURE. One unknown row per changed source file in a language the check does not read."""
    rows = []
    for repo in sorted(focus or ()):
        for f in sorted((changed or {}).get(repo) or ()):
            low = str(f).lower()
            ext = next((e for e in _UNREAD if low.endswith(e)), "")
            if ext:
                rows.append({"repo": repo, "file": f, "lang": _UNREAD[ext],
                             "why": f"{_UNREAD[ext]} code changed; Squad's contract check does not read "
                                    f"{_UNREAD[ext]} HTTP calls yet"})
    return rows[:20]


def no_cross_summary(ext: list) -> str:
    hosts = [e.get("host") for e in ext or [] if e.get("host")]
    tail = f" (external services out of scope: {', '.join(hosts[:4])})" if hosts else ""
    return ("No cross-repo calls changed" + tail + ".")[:140]


# ── titles / summaries in the PR's language ──────────────────────────────

_AR = re.compile(r"[\u0600-\u06FF]")


def lang_of_text(text: str) -> str:
    """PURE. 'ar' when the PR title/body is mostly Arabic, else 'en'."""
    t = str(text or "")
    letters = re.findall(r"[A-Za-z\u0600-\u06FF]", t)
    if not letters:
        return "en"
    return "ar" if len(_AR.findall(t)) >= 0.3 * len(letters) else "en"


def pr_lang(target_url: str, token: str) -> str:
    """The PR's language from its title + body (GitHub read). 'en' when unknown. Never raises."""
    m = re.search(r"github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)", target_url or "")
    if not (m and token):
        return "en"
    try:
        import httpx  # noqa: PLC0415
        r = httpx.get(f"https://api.github.com/repos/{m.group(1)}/pulls/{m.group(2)}",
                      headers={"Authorization": f"token {token}", "Accept": "application/vnd.github+json"},
                      timeout=15)
        pr = r.json() if r.status_code == 200 else {}
        return lang_of_text(f"{pr.get('title') or ''}\n{(pr.get('body') or '')[:3000]}")
    except Exception as e:  # noqa: BLE001
        _log.debug("clear_verdict.pr_lang_failed", error=type(e).__name__)
        return "en"


_T = {
    "en": {"no_cross": "No cross-repo calls changed", "verified": "Cross-repo calls verified",
           "violated": "Cross-repo call broken", "one": "Can't verify {call}", "many": "Can't verify {n} calls",
           "file": "Can't verify {file}", "why": "Can't verify: {why}", "head": "Squad could not decide these calls (not a proven break):",
           "ext": "External services (out of scope, not a project contract): {hosts}",
           "nc_body": "This PR does not add or change any call between the workspace's repositories."},
    "ar": {"no_cross": "لم يتغيّر أي استدعاء بين المستودعات", "verified": "تم التحقق من الاستدعاءات بين المستودعات",
           "violated": "استدعاء بين المستودعات لا يعمل", "one": "تعذّر التحقق من {call}",
           "many": "تعذّر التحقق من {n} استدعاءات", "file": "تعذّر التحقق من {file}", "why": "تعذّر التحقق: {why}",
           "head": "لم يستطع Squad الحكم على هذه الاستدعاءات (وليس هذا خللًا مثبتًا):",
           "ext": "خدمات خارجية (خارج نطاق التحقق، ليست عقدًا بين مشاريع المساحة): {hosts}",
           "nc_body": "هذا الطلب لا يضيف ولا يغيّر أي استدعاء بين مستودعات مساحة العمل."},
}


def _t(lang: str, key: str, **kw: Any) -> str:
    return (_T.get(lang) or _T["en"])[key].format(**kw)


def _short(p: str) -> str:
    return str(p or "").rsplit("/", 1)[-1]


def title(verdict: str, rt: Optional[dict], lang: str = "en") -> str:
    """The check-run title: what was decided, or exactly which call could not be."""
    rt = rt or {}
    from v2.contracts import pr_scope as _ps  # noqa: PLC0415
    if _ps.enabled():   # one text, the PR's language end to end
        return _ps.title(verdict, rt, lang)
    if verdict == "holds":
        return _t(lang, "no_cross" if rt.get("no_cross") else "verified")
    if verdict == "violated":
        return _t(lang, "violated")
    calls = [u for u in rt.get("unknown") or [] if u.get("path")]
    if len(calls) == 1:
        u = calls[0]
        return _t(lang, "one", call=f"{u.get('method')} {u.get('path')} ({_short(u.get('file'))}:{u.get('line')})")[:120]
    if calls:
        return _t(lang, "many", n=len(calls))
    files = [u for u in rt.get("unknown") or [] if u.get("file")]
    if files:
        return _t(lang, "file", file=_short(files[0].get("file")))[:120]
    why = str(((rt.get("unknown") or [{}])[0]).get("why") or "")
    return _t(lang, "why", why=why or "no PR head to check")[:120]


def summary(verdict: str, rt: Optional[dict], detail_md: str, lang: str = "en") -> str:
    """The check-run summary: the localized header + route_truth's per-call report."""
    rt = rt or {}
    from v2.contracts import pr_scope as _ps  # noqa: PLC0415
    if _ps.enabled():   # verdict line + the PR's own items; never the English dump
        return _ps.summary(verdict, rt, lang)
    hosts = ", ".join(e.get("host") for e in (rt.get("external") or [])[:30] if e.get("host"))
    lines = []
    if verdict == "holds" and rt.get("no_cross"):
        lines.append(_t(lang, "nc_body"))
        if hosts:
            lines.append(_t(lang, "ext", hosts=hosts))
        return "\n\n".join(lines)
    if verdict == "unverified":
        lines.append(_t(lang, "head"))       # route_truth's report below names every call, file:line and why
    lines.append(detail_md or "")
    return "\n\n".join(x for x in lines if x).strip()


__all__ = ["enabled", "own_names", "own_host", "unsupported_rows", "no_cross_summary",
           "lang_of_text", "pr_lang", "title", "summary"]
