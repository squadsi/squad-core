"""v2/orchestration/pr_ready_early.py — the "PR ready" notice goes out when the
PR is CREATED, not after the finalize checks.

Measured 2026-11-01 (Acme project, steps 98-100): the PR existed on GitHub
2.7-5.7 min before Squad told anyone — finalize ran the route check on the PR
head (86-160 s), redgreen apply, the success gate, THEN pr_review_notify, and
the project's "🔀 PR ready for review" card only went out at the tick after the
spec finished.

Now, right after the PR opens (finalize_contracts.after_pr_open):
  * project step (epic session): the project tick is kicked
    (initiatives/step_kick.on_pr_opened) → progress.observe sees the PR
    (live_prs) and sends the existing PR card immediately; that card is
    EDITED in place later (CI result, merged) by the existing progress path;
  * the reviewer ping (pr_review_notify) is sent now, marked "checks still
    running". At finalize the same PR is never announced again
    (finalize_rows); the gate result only follows up when it says don't merge.

Idempotent per session + PR url (in memory + session.data, so a re-finalize
after a restart does not re-announce). Never raises.
Rollback: pr-ready-early off (finalize-time notice, 2-min batched PR card).
"""
from __future__ import annotations

from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.pr_ready_early")

DATA_KEY = "pr_ready_notified"
_MEM: dict = {}


def enabled() -> bool:
    return True


def _sid(session: Any) -> str:
    return str((session or {}).get("id") or "") if isinstance(session, dict) else ""


def notified_urls(session: Any) -> set:
    out = set(_MEM.get(_sid(session)) or ())
    data = (session.get("data") or {}) if isinstance(session, dict) else {}
    v = data.get(DATA_KEY) if isinstance(data, dict) else None
    if isinstance(v, list):
        out |= {str(u) for u in v if u}
    return out


def _mark(session: Any, url: str, persist: Optional[Callable] = None) -> None:
    sid = _sid(session)
    urls = sorted(notified_urls(session) | {url})
    if len(_MEM) > 500:
        for k in list(_MEM)[:250]:
            _MEM.pop(k, None)
    _MEM[sid] = set(urls)
    if isinstance(session, dict) and isinstance(session.get("data"), dict):
        session["data"][DATA_KEY] = urls
    if not sid:
        return
    try:
        if persist is None:
            from v2.orchestration import session_manager as _sm  # noqa: PLC0415
            persist = _sm.update
        persist(sid, data={DATA_KEY: urls})
    except Exception as e:  # noqa: BLE001 — memory copy still dedupes in this process
        _log.warning("pr_ready_early.persist_failed", error=type(e).__name__)


async def on_pr_opened(*, session: Any, spec_id: str, project_id: str, project: Optional[dict],
                       pr_url: str, kick: Optional[Callable] = None,
                       notify: Optional[Callable] = None,
                       persist: Optional[Callable] = None) -> dict:
    """Announce one just-opened PR. Returns {kicked, sent, dup?}. Never raises."""
    out: dict = {"kicked": False, "sent": 0}
    url = (pr_url or "").strip()
    if not url:
        return out
    if url in notified_urls(session):
        out["dup"] = True
        return out
    phone = str((session or {}).get("phone") or "") if isinstance(session, dict) else ""
    try:
        if kick is None:
            from initiatives import step_kick  # noqa: PLC0415
            kick = step_kick.on_pr_opened
        out["kicked"] = bool(kick(phone, url))
    except Exception as e:  # noqa: BLE001 — the next tick still sends the PR card
        _log.warning("pr_ready_early.kick_failed", error=type(e).__name__)
    try:
        if notify is None:
            from v2.orchestration import pr_review_notify as _prn  # noqa: PLC0415
            notify = _prn.notify_reviewers
        out["sent"] = int(await notify(spec_id=spec_id, ms_rows=[{"pr_url": url, "project_id": project_id}],
                                       projects={project_id: project or {}}, early=True) or 0)
    except Exception as e:  # noqa: BLE001 — finalize must never break on a notice
        _log.warning("pr_ready_early.notify_failed", error=type(e).__name__)
    _mark(session, url, persist)
    _log.info("pr_ready_early.sent", spec=(spec_id or "")[:16], pr=url[-60:],
              kicked=out["kicked"], sent=out["sent"])
    return out


def finalize_rows(session: Any, rows: Optional[list]) -> list:
    """finalize's reviewer rows minus the PRs already announced at creation."""
    rows = list(rows or [])
    done = notified_urls(session)
    return [r for r in rows
            if not (isinstance(r, dict) and (r.get("pr_url") or "").strip() in done)]


def early_rows(session: Any, rows: Optional[list]) -> list:
    """The finalize rows whose PR WAS announced early (gate follow-up candidates)."""
    done = notified_urls(session)
    return [r for r in rows or []
            if isinstance(r, dict) and (r.get("pr_url") or "").strip() in done]


async def finalize_notify(*, session: Any, spec_id: str, ms_rows: Optional[list],
                          projects: Optional[dict], build_gate: Optional[dict],
                          notify: Optional[Callable] = None) -> int:
    """finalize's reviewer ping: PRs not yet announced get the normal card (with
    the gate note); PRs announced at creation get a follow-up ONLY when the gate
    says don't merge. Never raises."""
    try:
        if notify is None:
            from v2.orchestration import pr_review_notify as _prn  # noqa: PLC0415
            notify = _prn.notify_reviewers
        sent = int(await notify(spec_id=spec_id, ms_rows=finalize_rows(session, ms_rows),
                                projects=projects, build_gate=build_gate) or 0)
        early = early_rows(session, ms_rows)
        if early:
            sent += int(await notify(spec_id=spec_id, ms_rows=early, projects=projects,
                                     build_gate=build_gate, followup=True) or 0)
        return sent
    except Exception as e:  # noqa: BLE001
        _log.warning("pr_ready_early.finalize_notify_failed", error=type(e).__name__)
        return 0


__all__ = ["enabled", "on_pr_opened", "finalize_rows", "early_rows", "finalize_notify",
           "notified_urls", "DATA_KEY"]
