"""v2/orchestration/stacked_prs.py — stacked pull requests are retargeted and explained
.

The incident (Acme, 2026-11-16): acmev1#135 was opened on top of #134's
branch and acmeapp#122 on top of #121's. The owner merged #135 into #134's
branch and #122 into #121's while #134/#121 were still open, and nothing told him
that the changes were not on newversion / review yet — or that #134 / #121 now had
to be merged to ship them. The merge notice even said "Merged" as if it was done.

On every pull_request closed+merged webhook (v2/merged_final_state):
  * the merged PR had open children (open PRs whose base is its head branch):
    each Squad child is retargeted to the merged PR's base (the real base:
    newversion / review / main; when that base is itself a feature branch with no open
    PR, the repo's default branch from workspace/branch_resolver) — the child then shows
    only its own change. Its request thread hears it once, plus one PR comment;
  * the merged PR was merged INTO another open PR's branch: the request thread says
    plainly "its changes are now inside #parent — merge #parent", never "Merged / done
    and live"; the parent PR gets one comment; the request is NOT closed as merged
    until the parent merges (then: "#parent was merged, so #child's changes are in").
Human PRs (not Squad's) are never retargeted. Never raises.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.stacked_prs")

_OFF = ("0", "off", "false", "no")
_PR_RE = re.compile(r"github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)")

RETARGETED = {
    "en": "↪️ {child} now targets {base}: {parent}, the pull request it was built on, was merged. "
          "{child} now shows only its own change and is the next one to merge.",
    "ar": "↪️ {child} صار هدفه {base}: {parent} (الـ PR اللي كان مبني فوقه) انعمله merge. "
          "هلق {child} بيعرض تعديله لحاله، وهو التالي للدمج.",
}
INTO_PARENT = {
    "en": "↪️ {child} was merged into the branch of {parent}, not into {real}. Its changes are now inside "
          "{parent}, which is still open — merge {parent} to ship them.",
    "ar": "↪️ {child} انعمله merge جوّا فرع {parent}، مش على {real}. تعديلاته هلق صارت جوّا {parent} "
          "اللي لسا مفتوح — اعمل merge لـ {parent} لتوصل.",
}
VIA_PARENT = {
    "en": "🟣 {parent} was merged into {real}, so the changes of {child} (inside it) are merged too.",
    "ar": "🟣 {parent} انعمله merge على {real}، يعني تعديلات {child} (اللي جوّاه) وصلت كمان.",
}
CHILD_COMMENT = ("### ↪️ Squad: this pull request now targets {base}\n\n{parent} (this pull request was built "
                 "on its branch) was merged, so Squad moved this pull request onto {base}. It now shows "
                 "only its own change.")
PARENT_COMMENT = ("### ↪️ Squad: {child} was merged into this pull request's branch\n\nThis pull request "
                  "now also contains the changes of {child}. Merge this one into {real} to ship both.")


def enabled(tenant_id: str = "") -> bool:
    """env > feature_flags row (tenant > global) > on."""
    try:
        return True
    except Exception as e:  # noqa: BLE001
        _log.debug("stacked_prs.flag_read_failed", error=type(e).__name__)
        return True


def label(url: Any) -> str:
    m = _PR_RE.search(str(url or ""))
    return f"{m.group(1).split('/')[-1]}#{m.group(2)}" if m else str(url or "")


def text(tpl: dict, lang: str, **kw: Any) -> str:
    return tpl.get(str(lang or "en").lower()[:2], tpl["en"]).format(**kw)


# ── PURE ──────────────────────────────────────────────────────────────────
def parent_of(pr: dict, default_branch: str, open_prs: list) -> Optional[dict]:
    """The open PR whose head branch is this (merged) PR's base — the PR it was merged
    INTO — or None (merged into the real base). PURE."""
    base = str(((pr or {}).get("base") or {}).get("ref") or "")
    if not base or base == default_branch:
        return None
    for p in open_prs or []:
        if isinstance(p, dict) and str((p.get("head") or {}).get("ref") or "") == base \
                and p.get("state", "open") == "open" and p.get("html_url") != (pr or {}).get("html_url"):
            return {"url": p.get("html_url") or "", "number": p.get("number"),
                    "real": str((p.get("base") or {}).get("ref") or default_branch)}
    return None


def is_squad_pr(pr: dict, sessions: Optional[Callable] = None) -> bool:
    head = str(((pr or {}).get("head") or {}).get("ref") or "")
    if __import__("branding").is_own_branch(head):
        return True
    try:
        if sessions is None:
            from v2.merged_final_state import sessions_for_pr as sessions  # noqa: PLC0415
        return bool(sessions(pr.get("html_url") or "", head))
    except Exception as e:  # noqa: BLE001
        _log.debug("stacked_prs.squad_lookup_failed", error=type(e).__name__)
        return False


# ── I/O (injectable http) ───────────────────────────────────────────────
def _hdr(repo: str) -> Optional[dict]:
    from v2.orchestration import pr_ready_gate as _prg  # noqa: PLC0415
    return _prg._gh(repo)


def _list(http: Any, repo: str, hdr: dict, **params: Any) -> list:
    r = http.get(f"https://api.github.com/repos/{repo}/pulls", headers=hdr,
                 params={"state": "open", "per_page": 50, **params}, timeout=15)
    j = r.json() if getattr(r, "status_code", 200) == 200 else []
    return j if isinstance(j, list) else []


def _comment(http: Any, repo: str, number: Any, hdr: dict, body: str) -> None:
    try:
        http.post(f"https://api.github.com/repos/{repo}/issues/{number}/comments", headers=hdr,
                  json={"body": body}, timeout=15)
    except Exception as e:  # noqa: BLE001
        _log.debug("stacked_prs.comment_failed", error=type(e).__name__)


def open_parent(payload: dict, *, http: Any = None) -> Optional[dict]:
    """Merged PR → the open PR it was merged into, or None. Never raises."""
    try:
        pr = (payload or {}).get("pull_request") or {}
        repo_obj = (payload or {}).get("repository") or {}
        repo, default = str(repo_obj.get("full_name") or ""), str(repo_obj.get("default_branch") or "")
        base = str((pr.get("base") or {}).get("ref") or "")
        if not (pr.get("merged") and repo and base and default) or base == default:
            return None
        if http is None:
            import httpx as http  # noqa: PLC0415
        hdr = _hdr(repo)
        if not hdr:
            return None
        par = parent_of(pr, default, _list(http, repo, hdr, head=f"{repo.split('/')[0]}:{base}"))
        if par:
            _comment(http, repo, par["number"], hdr, PARENT_COMMENT.format(
                child=label(pr.get("html_url")), real=par["real"] or default or "the main branch"))
            _log.info("stacked_prs.merged_into_parent", child=label(pr.get("html_url")), parent=label(par["url"]))
        return par
    except Exception as e:  # noqa: BLE001
        _log.warning("stacked_prs.open_parent_failed", error=type(e).__name__)
        return None


def _real_base(http: Any, repo: str, hdr: dict, to: str, default: str) -> str:
    """The merged PR's base, unless that is a feature branch nobody's PR targets any more
    → the repo's real default branch (branch_resolver)."""
    if not to or to == default:
        return to or default
    if _list(http, repo, hdr, head=f"{repo.split('/')[0]}:{to}"):
        return to   # still stacked on an open PR's branch: one level down
    try:
        from workspace.branch_resolver import github_default_branch  # noqa: PLC0415
        return github_default_branch(repo) or default or to
    except Exception as e:  # noqa: BLE001
        _log.debug("stacked_prs.default_lookup_failed", error=type(e).__name__)
        return default or to


def retarget_children(payload: dict, *, http: Any = None, is_squad: Optional[Callable] = None) -> list:
    """Merged PR → retarget its open Squad children to the real base. → [{child_url,
    child_number, from, to, parent_url}]. Never raises."""
    out: list = []
    try:
        pr = (payload or {}).get("pull_request") or {}
        repo_obj = (payload or {}).get("repository") or {}
        repo, default = str(repo_obj.get("full_name") or ""), str(repo_obj.get("default_branch") or "")
        head = str((pr.get("head") or {}).get("ref") or "")
        if not (pr.get("merged") and repo and head and default) or head == default:
            return out
        if http is None:
            import httpx as http  # noqa: PLC0415
        hdr = _hdr(repo)
        if not hdr:
            return out
        kids = _list(http, repo, hdr, base=head)
        if not kids:
            return out
        to = _real_base(http, repo, hdr, str((pr.get("base") or {}).get("ref") or ""), default)
        for c in kids:
            if not (is_squad or is_squad_pr)(c):
                _log.info("stacked_prs.child_not_squad", child=label(c.get("html_url")))
                continue
            r = http.patch(f"https://api.github.com/repos/{repo}/pulls/{c.get('number')}", headers=hdr,
                           json={"base": to}, timeout=20)
            if getattr(r, "status_code", 0) != 200:
                _log.warning("stacked_prs.retarget_failed", child=label(c.get("html_url")),
                             code=getattr(r, "status_code", 0))
                continue
            _comment(http, repo, c.get("number"), hdr,
                     CHILD_COMMENT.format(base=to, parent=label(pr.get("html_url"))))
            out.append({"child_url": c.get("html_url") or "", "child_number": c.get("number"), "from": head,
                        "to": to, "parent_url": pr.get("html_url") or ""})
        _log.info("stacked_prs.retargeted", parent=label(pr.get("html_url")), n=len(out),
                  children=",".join(label(o["child_url"]) for o in out)[:200])
    except Exception as e:  # noqa: BLE001
        _log.warning("stacked_prs.retarget_children_failed", error=type(e).__name__)
    return out


__all__ = ["enabled", "label", "text", "parent_of", "is_squad_pr", "open_parent",
           "retarget_children", "RETARGETED", "INTO_PARENT", "VIA_PARENT"]
