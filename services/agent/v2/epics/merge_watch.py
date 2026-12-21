"""v2/epics/merge_watch.py — M3.0: has an epic-spec's PR(s) merged yet?

A spec opens ONE PR per project (multi-repo spec → 2-3 PRs), so an epic-spec is
"merged" only when EVERY url in epic_specs.pr_urls is merged. The existing GitHub
webhook updates a V1 table, never specs/epics — so epics polls the GitHub REST API
(there is no `gh` CLI in the agent container) using the same token helper the
hunter uses (identity/github_token). This is how a phase learns it is complete and
the next phase may start (the founder's 8 PM merges are the phase boundary).

Pure helpers (parse_pr_url, all_merged, phase_complete) are unit-tested; the REST
check takes an injectable http client so it runs offline in tests.
"""
from __future__ import annotations

import re
from typing import Any, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.epics.merge_watch")

_PR_RE = re.compile(r"github\.com/([^/]+/[^/]+)/pull/(\d+)")


def parse_pr_url(url: str) -> Optional[tuple]:
    """('owner/repo', number) from a GitHub PR URL, or None."""
    m = _PR_RE.search(url or "")
    if not m:
        return None
    return m.group(1), int(m.group(2))


def check_pr_merged(repo_full: str, number: int, *, token: str = "",
                    http: Any = None) -> Optional[bool]:
    """REST: is this PR merged? True/False, or None on transport error (unknown —
    caller must NOT treat None as merged). Uses `merged` (works for squash/rebase —
    GitHub marks the PR merged regardless of method)."""
    import httpx
    client = http or httpx.Client(timeout=30.0)
    try:
        headers = {"Accept": "application/vnd.github+json"}
        if token:
            headers["Authorization"] = f"token {token}"
        r = client.get(f"https://api.github.com/repos/{repo_full}/pulls/{number}",
                       headers=headers)
        if r.status_code != 200:
            _log.warning("merge_watch pr http %s (%s#%s)", r.status_code,
                         repo_full, number)
            return None
        return bool((r.json() or {}).get("merged"))
    except Exception as e:  # noqa: BLE001
        _log.warning("merge_watch pr check failed: %s", type(e).__name__)
        return None
    finally:
        if http is None:
            client.close()


def all_merged(statuses: list[Optional[bool]]) -> bool:
    """True only if there is ≥1 PR and EVERY one is definitively merged (True).
    An unknown (None) or open (False) PR → not all merged (fail-closed)."""
    return bool(statuses) and all(s is True for s in statuses)


def spec_merge_status(pr_urls: list[str], *, tenant_id: str = "",
                      token: str = "", http: Any = None) -> dict[str, Any]:
    """Check every PR of one epic-spec. Returns {total, merged, all_merged,
    pending:[urls]}. Resolves a repo token per PR when none is injected. Never
    raises — an unresolved PR counts as pending (fail-closed)."""
    out: dict[str, Any] = {"total": 0, "merged": 0, "all_merged": False,
                           "pending": []}
    urls = [u for u in (pr_urls or []) if u]
    out["total"] = len(urls)
    if not urls:
        return out
    states: list[Optional[bool]] = []
    for url in urls:
        parsed = parse_pr_url(url)
        if not parsed:
            states.append(None)
            out["pending"].append(url)
            continue
        repo_full, number = parsed
        tok = token or _token_for(repo_full)
        merged = check_pr_merged(repo_full, number, token=tok, http=http)
        states.append(merged)
        if merged:
            out["merged"] += 1
        else:
            out["pending"].append(url)
    out["all_merged"] = all_merged(states)
    return out


def _token_for(repo_full: str) -> str:
    try:
        from identity.github_token import get_github_token_for_repo
        return get_github_token_for_repo(repo_full) or ""
    except Exception as e:  # noqa: BLE001
        _log.debug("merge_watch token lookup skipped: %s", type(e).__name__)
        return ""


def phase_complete(spec_statuses: list[str]) -> bool:
    """A phase is complete when it has ≥1 spec and every spec is 'merged'
    (or 'skipped' — dropped by the decision-maker, no PR)."""
    return bool(spec_statuses) and all(s in ("merged", "skipped") for s in spec_statuses)


__all__ = ["parse_pr_url", "check_pr_merged", "all_merged", "spec_merge_status",
           "phase_complete"]
