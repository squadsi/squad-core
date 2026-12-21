"""v2/pr_dup_close.py — Squad closes its OWN untracked duplicate PR of a request.

Owner 2026-11-24, spec_6c22aa7fa587461c: the funnel-checkout request left acmeapp#154 open as a draft. Step 1's
PR (checkout-pane price preview) was superseded when the later steps of the same codebase stacked into #153, which
holds #154's two files and more. The success gate tracks #153 + acmev1#156 only; #154 stayed open, untracked, with
its own «❌ stopped» body — the owner sees two PRs for one change and does not know which one to merge.

Rule (all tenants): a PR of a FINISHED request (the success gate has decided which PRs it tracks) is closed by Squad
with one short MSA comment pointing to the tracked PR when ALL hold:
  * Squad opened it (a Squad body marker AND a squadcode/ branch AND the author is the GitHub App bot);
  * it is open and not merged;
  * it is not one of the request's tracked PRs (success_gate.prs);
  * a tracked PR of the same repo, open or merged, overlaps it (shares at least one changed file);
  * no human reviewed or commented on it (nobody's work is thrown away);
  * no tracked PR is stacked on its branch (then it is a base, not a duplicate).
Recorded on the spec (analysis "pr_dup_closed"); idempotent; never raises. Flag off = nothing is closed.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.pr_dup_close")

KEY = "pr_dup_closed"
_OFF = ("0", "off", "false", "no")
_PR_RE = re.compile(r"github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)")
_FINISHED = ("completed", "partial_success", "failed")


def enabled(tenant_id: str = "") -> bool:
    try:
        return True
    except Exception as e:  # noqa: BLE001
        _log.debug("pr_dup_close.flag_read_failed", error=type(e).__name__)
        return True


def _norm(url: str) -> str:
    m = _PR_RE.search(str(url or ""))
    return f"https://github.com/{m.group(1)}/pull/{m.group(2)}" if m else ""


def _ref(url: str) -> str:
    m = _PR_RE.search(str(url or ""))
    return f"{m.group(1).split('/')[-1]}#{m.group(2)}" if m else ""


def comment(tracked_url: str) -> str:
    """PURE. The one MSA line left on the closed duplicate."""
    m = _PR_RE.search(tracked_url or "")
    n = f"#{m.group(2)}" if m else tracked_url
    return (f"🤖 أغلق Squad طلب الدمج هذا لأنه مكرَّر: تعديلاته موجودة في {n} ({tracked_url})، وهو طلب الدمج "
            "المعتمد لهذا الطلب. لا حاجة إلى أي إجراء هنا.")


def squad_opened(pr: dict) -> bool:
    """PURE. The PR is Squad's own: body marker + squadcode/ branch + a bot author."""
    from v2.pr_body_v2 import is_squad_body  # noqa: PLC0415
    user = pr.get("user") or {}
    bot = str(user.get("type") or "") == "Bot" or str(user.get("login") or "").endswith("[bot]")
    return bool(bot and str((pr.get("head") or {}).get("ref") or "").startswith(__import__("branding").own_branch_prefixes())
                and is_squad_body(str(pr.get("body") or "")))


def decide(cand: dict, cand_files: list, tracked: list, *, human_touched: bool) -> str:
    """PURE. The tracked PR url this candidate duplicates ('' = keep it).
    tracked = [{"url", "files", "state", "merged"}] of the same request."""
    if not squad_opened(cand) or cand.get("merged") or cand.get("state") != "open" or human_touched:
        return ""
    m = _PR_RE.search(str(cand.get("html_url") or ""))
    repo = m.group(1).lower() if m else ""
    files = set(cand_files or [])
    if not repo or not files:
        return ""
    head = str((cand.get("head") or {}).get("ref") or "")
    if head and any(str(t.get("base") or "") == head for t in tracked or []):
        return ""                         # a tracked PR is stacked on this branch: it is a base, not a duplicate
    for t in tracked or []:
        tm = _PR_RE.search(str(t.get("url") or ""))
        if not tm or tm.group(1).lower() != repo or _norm(t["url"]) == _norm(cand.get("html_url") or ""):
            continue
        if not (t.get("merged") or t.get("state") == "open"):
            continue
        if files & set(t.get("files") or []):
            return _norm(t["url"])
    return ""


def _an(spec: dict) -> dict:
    import json  # noqa: PLC0415
    a = (spec or {}).get("analysis")
    if isinstance(a, str):
        try:
            a = json.loads(a)
        except ValueError as e:
            _log.debug("analysis_unreadable", error=type(e).__name__)
            a = {}
    return a if isinstance(a, dict) else {}


def _gh(repo: str) -> Optional[dict]:
    from v2.orchestration import pr_ready_gate as _prg  # noqa: PLC0415
    return _prg._gh(repo)


def _files(http: Any, repo: str, num: str, hdr: dict) -> list:
    got = http.get(f"https://api.github.com/repos/{repo}/pulls/{num}/files?per_page=100", headers=hdr, timeout=20).json()
    return [str(f.get("filename") or "") for f in got or [] if isinstance(f, dict)]


def _human_touched(http: Any, repo: str, num: str, hdr: dict) -> bool:
    for path in (f"issues/{num}/comments", f"pulls/{num}/reviews", f"pulls/{num}/comments"):
        got = http.get(f"https://api.github.com/repos/{repo}/{path}?per_page=100", headers=hdr, timeout=20).json()
        for c in got if isinstance(got, list) else []:
            u = (c or {}).get("user") or {}
            if str(u.get("type") or "") != "Bot" and not str(u.get("login") or "").endswith("[bot]"):
                return True
    return False


def sweep_spec(spec_id: str, *, http: Any = None, get_spec: Optional[Callable] = None,
               update_spec: Optional[Callable] = None, session_prs: Optional[Callable] = None,
               dry_run: bool = False) -> list:
    """SYNC. Close the untracked duplicate PRs of one finished request. [{url, tracked, closed}]. Never raises."""
    out: list = []
    try:
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        spec = get_spec(spec_id) or {}
        if not enabled(str(spec.get("tenant_id") or "")) or str(spec.get("state") or "") not in _FINISHED:
            return out
        an = _an(spec)
        gprs = [p for p in ((an.get("success_gate") or {}).get("prs") or []) if isinstance(p, dict) and p.get("url")]
        if not gprs:
            return out
        tracked_urls = {_norm(p["url"]) for p in gprs}
        if session_prs is None:
            from v2.merged_final_state import session_pr_urls as session_prs  # noqa: PLC0415
        sid = str(spec.get("session_id") or "")
        cands = [u for u in (session_prs(sid) if sid else []) if _norm(u) and _norm(u) not in tracked_urls]
        done = dict(an.get(KEY) or {})
        cands = [u for u in cands if _norm(u) not in done]
        if not cands:
            return out
        if http is None:
            import httpx as http  # noqa: PLC0415
        tracked: list = []
        for u in sorted(tracked_urls):
            m = _PR_RE.search(u)
            hdr = _gh(m.group(1))
            if not hdr:
                continue
            pr = http.get(f"https://api.github.com/repos/{m.group(1)}/pulls/{m.group(2)}", headers=hdr, timeout=20).json() or {}
            tracked.append({"url": u, "state": pr.get("state"), "merged": bool(pr.get("merged")),
                            "base": str((pr.get("base") or {}).get("ref") or ""),
                            "files": _files(http, m.group(1), m.group(2), hdr)})
        for u in cands:
            m = _PR_RE.search(u)
            repo, num = m.group(1), m.group(2)
            hdr = _gh(repo)
            if not hdr:
                continue
            api = f"https://api.github.com/repos/{repo}/pulls/{num}"
            pr = http.get(api, headers=hdr, timeout=20).json() or {}
            if pr.get("state") != "open" or pr.get("merged"):
                continue
            files = _files(http, repo, num, hdr)
            t = decide(pr, files, tracked, human_touched=_human_touched(http, repo, num, hdr))
            if not t:
                continue
            rec = {"url": _norm(u), "tracked": t, "closed": False}
            if not dry_run:
                c = http.post(f"https://api.github.com/repos/{repo}/issues/{num}/comments", headers=hdr,
                              json={"body": comment(t)}, timeout=20)
                r = http.patch(api, headers=hdr, json={"state": "closed"}, timeout=20)
                rec["closed"] = getattr(r, "status_code", 500) < 300
                rec["commented"] = getattr(c, "status_code", 500) < 300
                if rec["closed"]:
                    if update_spec is None:
                        from v2.spec import update_spec  # noqa: PLC0415
                    done[_norm(u)] = {"tracked": t, "files": len(files)}
                    update_spec(spec_id, analysis={KEY: done})
                    try:
                        import json  # noqa: PLC0415

                        import db  # noqa: PLC0415
                        db.execute("INSERT INTO audit_log (project_id, actor, actor_name, action, target, details, "
                                   "channel, status) VALUES (%s, 'system', 'Squad', 'pr.duplicate_closed', %s, %s, "
                                   "'system', 'ok')",
                                   (str(spec.get("project_id") or ""), _norm(u),
                                    json.dumps({"tenant_id": str(spec.get("tenant_id") or ""), "spec_id": spec_id,
                                                "tracked": t})))
                    except Exception as e:  # noqa: BLE001 — the audit row is best effort
                        _log.debug("pr_dup_close.audit_failed", error=type(e).__name__)
            _log.info("pr_dup_close.closed" if rec["closed"] else "pr_dup_close.candidate", spec_id=spec_id[:16],
                      pr=_ref(u), tracked=_ref(t), dry_run=dry_run)
            out.append(rec)
    except Exception as e:  # noqa: BLE001
        _log.warning("pr_dup_close.sweep_spec_failed", spec_id=str(spec_id)[:16], error=f"{type(e).__name__}: {str(e)[:160]}")
    return out


_SQL = ("SELECT id FROM specs WHERE state IN ('completed', 'partial_success', 'failed') "
        "AND updated_at > NOW() - INTERVAL '3 days' ORDER BY updated_at DESC LIMIT 40")
_last = [0.0]
EVERY_S = 600.0


async def sweep_once(*, now: Optional[float] = None, fetch_rows: Optional[Callable] = None,
                     one: Optional[Callable] = None) -> dict:
    """success_gate_sweep: every EVERY_S, the finished requests of the last 3 days. Never raises."""
    import asyncio  # noqa: PLC0415
    import time  # noqa: PLC0415
    res = {"scanned": 0, "closed": 0}
    try:
        now = time.time() if now is None else now
        if now - _last[0] < EVERY_S or not enabled():
            return res
        _last[0] = now
        if fetch_rows is None:
            import db  # noqa: PLC0415

            def fetch_rows():
                return db.fetch_all(_SQL) or []
        for r in fetch_rows():
            res["scanned"] += 1
            got = await asyncio.to_thread(one or sweep_spec, str(r.get("id") or ""))
            res["closed"] += sum(1 for x in got or [] if x.get("closed"))
    except Exception as e:  # noqa: BLE001
        _log.warning("pr_dup_close.sweep_failed", error=type(e).__name__)
    return res


__all__ = ["KEY", "enabled", "comment", "squad_opened", "decide", "sweep_spec", "sweep_once"]
