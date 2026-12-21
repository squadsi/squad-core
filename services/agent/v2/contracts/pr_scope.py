"""v2/contracts/pr_scope.py — the "Squad contracts" check judges only what THIS PR did
(sq-contracts-noise, owner 2026-11-26 05:22: «ليه لحد الان بيطلعلي رسائل غبية وغريبة بكل PR»).

What was wrong (prod, spec_3a72efa0 — acmev1#159, v2#42, acmeapp#156, same text on all three):
  * a grey «تعذّر التحقق من funnel.service.ts» on all three PRs: the one request-wide verdict was posted on
    every PR, and its only "unknown" was not even real — two identical calls in that file
    (POST {base}/from-template, lines 604/608) were de-duplicated, so "raw call sites - extracted calls"
    read as «1 call builds its URL at runtime»;
  * an English body («Not verified: …», «**Route check: unknown** (758 call(s) checked)») and a dump of 231
    "already in the code before this PR" rows, most of them false: `${environment.API2}/v2/api/${type}/
    pricing/…` (a runtime segment where Django serves course|curriculum|consultancy) read as «route not
    served», `${this.apiUrl}/v1/study/…` got a third-party base (API_URL = 'https://tr.snapchat.com/v2/
    conversion' in ANOTHER file) glued in front, and an all-runtime path (/v2/{p}) was judged at all.

Rules:
  * each PR's check carries only rows that belong to that PR's repository (its own calls, or a route it
    changed that another repo calls); a PR with nothing of its own -> success, one short line;
  * a call built at runtime counts only when the PR's diff ADDED that call line (or, with no line
    information, when the file has more such calls than at the PR's base);
  * a runtime path segment ({p}, reorder-{p}) matches any served segment; a call whose resource
    path is ALL runtime is not judged (never «route not served»);
  * the check text is the PR's language end to end (Arabic: MSA, no English sentence): a verdict line and
    only the PR's own items; the rows already in the code before the PR are never listed — at most one
    line with the count of real mismatches.
Never raises.
"""
from __future__ import annotations

import re
from typing import Any, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.contracts.pr_scope")

def enabled() -> bool:
    try:
        return True
    except Exception as e:  # noqa: BLE001 — a flag read never breaks the check
        _log.debug("pr_scope.flag_failed", error=type(e).__name__)
        return True


# ── diff lines ───────────────────────────────────────────────────────────

_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def added_lines(patch: str) -> set:
    """PURE. Head-side line numbers a unified-diff patch ADDS."""
    out: set = set()
    n = 0
    for ln in str(patch or "").splitlines():
        m = _HUNK.match(ln)
        if m:
            n = int(m.group(1))
            continue
        if not n:
            continue
        if ln.startswith("+"):
            out.add(n)
            n += 1
        elif ln.startswith("-") or ln.startswith("\\"):
            continue
        else:
            n += 1
    return out


# ── runtime path segments ────────────────────────────────────────────────

_PARAM = re.compile(r"^(\{[^}]*\}|\$\{[^}]*\}|:[\w-]+)$")


def _dyn(seg: str) -> bool:
    """A consumer segment built at runtime: {p}, ${x}, reorder- (a folded reorder-${t})."""
    s = str(seg or "")
    return bool(_PARAM.match(s)) or "{" in s or s.endswith(("-", "_", "=")) or s.startswith(("-", "_"))


def _segs(path: str) -> list:
    from v2.contracts import route_existence as _rex  # noqa: PLC0415
    return _rex._raw_resource_segs(str(path or "").split("?", 1)[0])


def all_dynamic(path: str) -> bool:
    """PURE. True when every resource segment of the call is built at runtime (/v2/{p},
    /v1/{p}{p}) — nothing static to check against a route table."""
    segs = _segs(path)
    return not segs or all(_dyn(s) for s in segs)


def has_dynamic(path: str) -> bool:
    return any(_dyn(s) for s in _segs(path))


def wild_match(call_path: str, route_path: str) -> bool:
    """PURE. The call's runtime segments absorb any served segment at the same depth (and a served
    {param} absorbs any call segment); every static pair must be equal, and at least one static
    distinctive segment must agree."""
    cs, ps = _segs(call_path), _segs(route_path)
    if not cs or len(cs) != len(ps):
        return False
    hit = False
    for c, p in zip(cs, ps):
        if _dyn(c) or _PARAM.match(p):
            continue
        if c != p:
            return False
        if len(c) >= 3:
            hit = True
    return hit


# ── per-PR view of a request-wide result ────────────────────────────────

def _low(s: Any) -> str:
    return str(s or "").lower()


def for_repo(rt: Optional[dict], repo: str) -> dict:
    """PURE. The route-truth result as THIS PR's repository sees it: its own calls (consumer), and a route
    it changed that another repo calls (producer). The verdict is recomputed from those rows only."""
    from v2.contracts import route_truth as _rt  # noqa: PLC0415
    rt = dict(rt or {})
    r = _low(repo)
    if not r or "/" not in r or rt.get("no_cross"):
        return rt
    viol = [v for v in rt.get("violations") or [] if isinstance(v, dict) and (   # a producer PR owns only a route
        _low(v.get("consumer")) == r or (_low(v.get("producer")) == r            # it removed (served before)
                                         and "served before this PR" in str(v.get("why") or "")))]
    unk_all = rt.get("unknown") or []
    unk = [u for u in unk_all if isinstance(u, dict) and (
        _low(u.get("repo")) == r or (not u.get("repo") and not u.get("file") and not u.get("path")))]
    pre = [p for p in rt.get("preexisting") or [] if isinstance(p, dict) and (
        _low(p.get("consumer") or p.get("repo")) == r or _low(p.get("producer")) == r)]
    own = int(next((n for k, n in (rt.get("own_checked") or {}).items() if _low(k) == r), 0) or 0)
    out = {**rt, "violations": viol, "unknown": unk, "preexisting": pre, "own": own, "repo": repo,
           "all_checked": rt.get("checked", 0), "all_unknown": len(unk_all)}
    out.pop("no_cross", None)
    if viol:
        out["verdict"] = _rt.VIOLATED
    elif unk:
        out["verdict"] = _rt.UNKNOWN
    else:
        out["verdict"] = _rt.VERIFIED
        if not own:
            out["no_cross"] = True
    out["summary"] = ("No cross-repo calls changed." if out.get("no_cross") else
                      _rt.summary(out["verdict"], out.get("checked", 0), viol, unk))   # the English status line
    return out


# ── text (the PR's language; Arabic = MSA, no English sentence) ─────────

_T = {
    "ar": {
        "no_cross": "لا يغيّر هذا الطلب أي استدعاء بين خدمات المشروع",
        "verified": "تم التحقق من الاستدعاءات التي أضافها هذا الطلب أو غيّرها ({n}): كلها تصل إلى مسارات موجودة",
        "violated": "استدعاء أضافه هذا الطلب لا يصل إلى مسار موجود",
        "unknown": "تعذّر التحقق من استدعاءات أضافها هذا الطلب ({n})",
        "t_no_cross": "لا تغيير في الاستدعاءات بين الخدمات",
        "t_verified": "تم التحقق من الاستدعاءات بين الخدمات",
        "t_violated": "استدعاء لا يصل إلى مسار موجود",
        "t_one": "تعذّر التحقق من {call}",
        "t_many": "تعذّر التحقق من {n} استدعاءات",
        "t_file": "تعذّر التحقق من استدعاء في {file}",
        "t_one_row": "تعذّر التحقق من استدعاء واحد",
        "t_unread": "تعذّر على Squad قراءة كود {svc} هذه المرة، وليس هذا خللًا في الطلب",
        "row_v": "- ❌ `{method} {path}` في `{file}:{line}` — {why}",
        "row_u": "- ❔ `{method} {path}` في `{file}:{line}` — {why}",
        "row_f": "- ❔ `{file}` — {why}",
        "pre": "ملاحظة: في الكود السابق لهذا الطلب استدعاءات لا تطابق مسارًا معروفًا ({n})، ولا تُحتسب على هذا الطلب.",
        "not_served": "المسار غير موجود في {svc}",
        "only_as": "تخدم {svc} هذا المسار بطريقة {m} فقط",
        "served_before": "كان المسار موجودًا في {svc} قبل هذا الطلب وأزاله هذا الطلب",
        "dyn_n": "يُبنى عنوان {n} من الاستدعاءات وقت التشغيل، ولا يمكن معرفة وجهته من الكود",
        "dyn_call": "يُبنى عنوانه وقت التشغيل، ولا يمكن معرفة وجهته من الكود",
        "unbound": "لا يمكن معرفة الخدمة التي يصل إليها",
        "unread": "تعذّرت قراءة مسارات {svc}",
        "auth": "لا تقبل {svc} طريقة المصادقة التي يرسلها هذا الاستدعاء",
        "lang": "تغيّر كود بلغة {lang} لا يقرأ Squad استدعاءاتها بعد",
        "other": "تعذّر الحكم عليه",
    },
    "en": {
        "no_cross": "This PR does not change any call between the project's services",
        "verified": "Calls this PR added or changed verified ({n}): every one reaches a served route",
        "violated": "A call this PR added does not reach a served route",
        "unknown": "Could not verify calls this PR added ({n})",
        "t_no_cross": "No cross-repo calls changed",
        "t_verified": "Cross-service calls verified",
        "t_violated": "Call does not reach a served route",  # en status line = route_truth.summary
        "t_one": "Can't verify {call}",
        "t_many": "Can't verify {n} calls",
        "t_file": "Can't verify a call in {file}",
        "t_one_row": "Can't verify one call",
        "t_unread": "Squad couldn't read {svc}'s code this time; not a problem in this PR",
        "row_v": "- ❌ `{method} {path}` in `{file}:{line}` — {why}",
        "row_u": "- ❔ `{method} {path}` in `{file}:{line}` — {why}",
        "row_f": "- ❔ `{file}` — {why}",
        "pre": "Note: calls already in the code before this PR match no known route ({n}); not counted.",
        "not_served": "{svc} does not serve this route",
        "only_as": "{svc} serves this route only as {m}",
        "served_before": "{svc} served it before this PR and this PR removed it",
        "dyn_n": "{n} call(s) build their URL at runtime; the target can't be read from the code",
        "dyn_call": "its URL is built at runtime; the target can't be read from the code",
        "unbound": "the service it reaches can't be determined",
        "unread": "{svc}'s routes couldn't be read",
        "auth": "{svc} does not accept the credential this call sends",
        "lang": "{lang} code changed; Squad does not read its calls yet",
        "other": "could not be decided",
    },
}


def _t(lang: str, key: str, **kw: Any) -> str:
    return (_T.get(lang) or _T["en"])[key].format(**kw)


def _short(p: Any) -> str:
    return str(p or "").rsplit("/", 1)[-1]


def _why(row: dict, lang: str) -> str:
    """The row's reason in the PR's language (never the English engine text in an Arabic check)."""
    w = str(row.get("why") or "")
    svc = _short(row.get("producer") or "").split(" (")[0]
    if lang != "ar" and w and not row.get("calls"):
        return w                           # an English PR keeps the engine's exact reason
    if row.get("lang"):
        return _t(lang, "lang", lang=row["lang"])
    if row.get("calls") or "built dynamically" in w or "at runtime" in w:
        return _t(lang, "dyn_n", n=row.get("calls")) if row.get("calls") else _t(lang, "dyn_call")
    if "served before this PR" in w:
        return _t(lang, "served_before", svc=svc)
    if w.startswith("served only as"):
        return _t(lang, "only_as", svc=svc, m=w.replace("served only as", "").split("(")[0].strip())
    if w.startswith("route not served") or "doesn't serve it" in w:
        return _t(lang, "not_served", svc=svc or _short(row.get("repo")))
    if "routes couldn't be read" in w or "source not readable" in w:
        return _t(lang, "unread", svc=_short(w.split("'s routes")[0]) if "'s routes" in w
                  else (svc or _short(row.get("repo")) or "—"))
    if w.startswith(("auth doesn't match", "needs the server key")):
        return _t(lang, "auth", svc=svc)
    if any(k in w for k in ("no base address", "matches no project", "couldn't resolve",
                            "served by no sibling", "not tied")):
        return _t(lang, "unbound")
    return _t(lang, "other") if lang == "ar" else (w or _t(lang, "other"))


def _row(row: dict, kind: str, lang: str) -> str:
    if row.get("path"):
        return _t(lang, "row_v" if kind == "v" else "row_u", method=row.get("method") or "",
                  path=row.get("path"), file=row.get("file") or "", line=row.get("line") or "?",
                  why=_why(row, lang))
    where = row.get("file") or _short(row.get("repo")) or "—"
    if row.get("file") and row.get("line"):
        where = f"{where}:{row['line']}"
    return _t(lang, "row_f", file=where, why=_why(row, lang))


def _real_pre(rt: dict) -> int:
    """Rows already in the code before the PR that are a real route mismatch (not "couldn't decide")."""
    return sum(1 for p in rt.get("preexisting") or [] if isinstance(p, dict) and p.get("kind") == "mismatch")


def _own(rt: dict) -> int:
    if "own" in rt:
        return int(rt.get("own") or 0)
    return sum(int(n or 0) for n in (rt.get("own_checked") or {}).values())


def _unread_only(rt: dict) -> str:
    """The service name when EVERY unknown row is "Squad couldn't read the code" (a Squad-side miss, not the PR's)."""
    us = [u for u in rt.get("unknown") or [] if isinstance(u, dict)]
    if not us or not all("source not readable" in str(u.get("why")) or "routes couldn't be read" in str(u.get("why"))
                         for u in us):
        return ""
    w = str(us[0].get("why") or "")
    return _short(w.split("'s routes")[0]) if "'s routes" in w else _short(us[0].get("repo")) or "—"


def title(verdict: str, rt: Optional[dict], lang: str = "ar") -> str:
    rt = rt or {}
    if verdict not in ("holds", "violated") and _unread_only(rt):
        return _t(lang, "t_unread", svc=_unread_only(rt))[:120]
    if verdict == "holds":
        return _t(lang, "t_no_cross" if rt.get("no_cross") or not _own(rt) else "t_verified")
    if verdict == "violated":
        return _t(lang, "t_violated")
    calls = [u for u in rt.get("unknown") or [] if isinstance(u, dict) and u.get("path")]
    if len(calls) == 1:
        u = calls[0]
        return _t(lang, "t_one", call=f"{u.get('method')} {u.get('path')} ({_short(u.get('file'))}:"
                                      f"{u.get('line')})")[:120]
    if calls:
        return _t(lang, "t_many", n=len(calls))
    files = [u for u in rt.get("unknown") or [] if isinstance(u, dict) and u.get("file")]
    if files:
        u = files[0]
        return _t(lang, "t_file", file=_short(u.get("file")) + (f":{u['line']}" if u.get("line") else ""))[:120]
    n = len(rt.get("unknown") or [])
    return _t(lang, "t_many", n=n) if n > 1 else _t(lang, "t_one_row")


def summary(verdict: str, rt: Optional[dict], lang: str = "ar") -> str:
    """The whole check-run body: one verdict line + only this PR's own items (+ one count line)."""
    rt = rt or {}
    vs = [v for v in rt.get("violations") or [] if isinstance(v, dict)]
    us = [u for u in rt.get("unknown") or [] if isinstance(u, dict)]
    lines = []
    if verdict not in ("holds", "violated") and not vs and _unread_only(rt):
        return _t(lang, "t_unread", svc=_unread_only(rt)) + "."
    if verdict == "holds":
        lines.append((_t(lang, "no_cross") if rt.get("no_cross") or not _own(rt)
                      else _t(lang, "verified", n=_own(rt))) + ".")
    elif verdict == "violated" or vs:
        lines.append(_t(lang, "violated") + ":")
        lines += [_row(v, "v", lang) for v in vs[:20]]
        if len(vs) > 20:
            lines.append(f"- … +{len(vs) - 20}")
    else:
        lines.append(_t(lang, "unknown", n=max(1, len(us))) + ":")
    if us and verdict != "holds":
        lines += [_row(u, "u", lang) for u in us[:20]]
        if len(us) > 20:
            lines.append(f"- … +{len(us) - 20}")
    n_pre = _real_pre(rt)
    if n_pre:
        lines.append("")
        lines.append(_t(lang, "pre", n=n_pre))
    return "\n".join(lines).strip()


def status_line(verdict: str, rt: Optional[dict], lang: str = "ar") -> str:
    """<=140-char commit-status description, same language rule."""
    key = {"verified": "holds", "violated": "violated", "unknown": "unverified"}.get(verdict, verdict)
    return title(key, rt or {}, lang)[:140]


def is_route_status(desc: str) -> bool:
    """PURE. A commit-status line this module wrote for a route verdict (any language) — the re-check may
    replace it (recheck._legacy_blocks keeps only a treaty-engine failure)."""
    d = str(desc or "")
    return any(d.startswith(_T[lg][k]) for lg in _T for k in ("t_violated", "t_one", "t_many", "t_file")
               if _T[lg][k].split("{")[0]) or d.startswith(("Auth doesn't match", "Not verified"))


__all__ = ["enabled", "is_route_status", "added_lines", "all_dynamic", "has_dynamic", "wild_match", "for_repo",
           "title", "summary", "status_line"]
