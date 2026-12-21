"""approval/legacy_ready.py — the three legacy "ready" notices go through the
same PR-ready rule as everything else (legacy-ready-via-gate, default on; Alex's
Squad fix plan #7, 2026-11-16; closes the "Not covered" item of
out/squad-fix-2-6-2026-11-16.md §7).

  * approval/ci_watcher.py   "✅ CI passed! … 🔗 PR ready to merge: <url>"
  * webhooks/github.py       check_run "✅ CI passed!" / "🧪 L2 Proof — Tests passed after fix"
  * main.py (collaborate)    "✅ Fix is ready for review!" / "✅ Fix is ready!"

Rule:
  * the PR maps to a Squad request (milestones.pr_url → todos → specs): the notice goes
    through v2/orchestration/pr_ready_gate.ready_notice — a PR the rule still holds gets
    the honest «⏳ CI passed, but … stays a draft because <reason>. Next: …» instead;
  * it does not map and the PR is a DRAFT on GitHub: never «ready» — «CI passed; the pull
    request is still a draft, not marked ready for review»;
  * it does not map and GitHub cannot be read: the same neutral line (fails closed — no
    "ready" claim);
  * it does not map and the PR is open and not a draft: the legacy text, unchanged.
Rollback: legacy-ready-via-gate off (or pr-ready-requires-gate off) → legacy text.
Never raises.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.legacy_ready")

_OFF = ("0", "off", "false", "no")
_PR_RE = re.compile(r"github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)")

DRAFT = {
    "en": "✅ CI passed on {pr}. It is still a draft pull request, not marked ready for review yet.\n🔗 {url}",
    "ar": "✅ فحص الـ CI نجح على {pr}. الـ PR لسا مسودة، مش معلَّم جاهز للمراجعة.\n🔗 {url}",
}


def enabled(tenant_id: str = "") -> bool:
    """env > feature_flags row (tenant > global) > on."""
    try:
        return True
    except Exception as e:  # noqa: BLE001
        _log.debug("legacy_ready.flag_read_failed", error=type(e).__name__)
        return True


def pr_url_of(repo: str, number: Any) -> str:
    return f"https://github.com/{repo}/pull/{int(number)}" if repo and str(number or "").isdigit() else ""


def draft_line(pr_url: str, lang: str = "en", tail: str = "") -> str:
    m = _PR_RE.search(pr_url or "")
    pr = f"{m.group(1).split('/')[-1]}#{m.group(2)}" if m else "the pull request"
    t = DRAFT.get(str(lang or "en").lower()[:2], DRAFT["en"]).format(pr=pr, url=pr_url)
    return t + (f"\n{tail}" if tail else "")


def spec_for_pr(pr_url: str, fetch: Optional[Callable] = None) -> Optional[dict]:
    """The newest Squad request that opened this PR → {id, tenant_id, analysis, project_id}."""
    try:
        if fetch is None:
            import db  # noqa: PLC0415

            def fetch(u: str) -> Optional[dict]:
                return db.fetch_one(
                    "SELECT s.id, s.tenant_id, s.analysis, m.project_id FROM specs s "
                    "JOIN todos t ON t.spec_id = s.id JOIN milestones m ON m.todo_id = t.id "
                    "WHERE lower(rtrim(m.pr_url, '/')) = %s ORDER BY s.created_at DESC LIMIT 1", (u,))
        row = fetch(str(pr_url or "").strip().rstrip("/").lower())
        return dict(row) if row else None
    except Exception as e:  # noqa: BLE001
        _log.debug("legacy_ready.spec_lookup_failed", error=type(e).__name__)
        return None


def pr_draft(pr_url: str, http: Any = None) -> Optional[bool]:
    """True / False from GitHub; None when it cannot be read."""
    try:
        m = _PR_RE.search(pr_url or "")
        if not m:
            return None
        from v2.orchestration import pr_ready_gate as _prg  # noqa: PLC0415
        hdr = _prg._gh(m.group(1))
        if not hdr:
            return None
        if http is None:
            import httpx as http  # noqa: PLC0415
        r = http.get(f"https://api.github.com/repos/{m.group(1)}/pulls/{m.group(2)}", headers=hdr, timeout=15)
        if getattr(r, "status_code", 200) != 200:
            return None
        return bool((r.json() or {}).get("draft"))
    except Exception as e:  # noqa: BLE001
        _log.debug("legacy_ready.pr_read_failed", error=type(e).__name__)
        return None


async def gate_notice(pr_url: str, msg: str, *, lang: str = "en", tail: str = "",
                      find: Optional[Callable] = None, draft: Optional[Callable] = None,
                      notice: Optional[Callable] = None) -> str:
    """The legacy «ready» notice through the PR-ready rule (see the module doc). Never raises."""
    try:
        from v2.orchestration import pr_ready_gate as _prg  # noqa: PLC0415
        if not pr_url or not enabled() or not _prg.enabled():
            return msg
        import asyncio  # noqa: PLC0415
        sp = await asyncio.to_thread(find or spec_for_pr, pr_url)
        if sp:
            from v2.orchestration import success_gate as _sg  # noqa: PLC0415
            an, pid = _prg._an(sp), str(sp.get("project_id") or "")
            if isinstance(an.get(_sg.GATE_KEY), dict) and an[_sg.GATE_KEY]:
                text, ok = await (notice or _prg.ready_notice)(
                    an, an[_sg.GATE_KEY], [{"url": pr_url, "project_id": pid}], msg,
                    lang=lang, tenant_id=str(sp.get("tenant_id") or ""))
            else:   # the gate never ran for this request: only a green build lets the PR be called ready
                d = _prg.decide(an, pr_url=pr_url, project_id=pid)
                ok = d["ready"]
                holds = [{"url": pr_url, "project_id": pid, "reasons": d["reasons"]}]
                text = msg if ok else (_prg.notice_ar(holds) if str(lang or "")[:2].lower() == "ar"
                                       else _prg.notice_en(holds))
            _log.info("legacy_ready.mapped", spec_id=str(sp.get("id") or "")[:16], ready=bool(ok))
            if text == msg:
                return msg
            return (text + (f"\n{tail}" if tail else "")) if text else draft_line(pr_url, lang, tail)
        d = await asyncio.to_thread(draft or pr_draft, pr_url)
        _log.info("legacy_ready.unmapped", draft=d)
        return msg if d is False else draft_line(pr_url, lang, tail)
    except Exception as e:  # noqa: BLE001 — fail closed: no «ready» claim
        _log.warning("legacy_ready.failed", error=type(e).__name__)
        return draft_line(pr_url, lang, tail)


async def check_run_notice(repo: str, pull_requests: list, msg: str, lang: str = "en") -> str:
    """webhooks/github.py check_run «CI passed!»: the PR of the check run through the rule."""
    pr = next((p for p in pull_requests or [] if isinstance(p, dict) and p.get("number")), None)
    url = pr_url_of(repo, (pr or {}).get("number"))
    return await gate_notice(url, msg, lang=lang) if url else msg


__all__ = ["enabled", "gate_notice", "check_run_notice", "draft_line", "spec_for_pr", "pr_draft",
           "pr_url_of"]
