"""UNKNOWN contract verdict as a real neutral Check Run.

Commit statuses have no "neutral" state, so the tri-state UNKNOWN verdict is
posted as a `success` status titled "Couldn't verify" (contract_status). When
the Squad GitHub App holds `checks: write`, this module ALSO posts a
completed Check Run named "Squad contracts", conclusion `neutral`, title
"Couldn't verify", with the reason as summary — GitHub renders it as the grey
neutral it is.

The commit status `squadcode/contract-compliance` is still resolved by the
caller: pending-first already set it `pending` on this head, so skipping it
would leave the PR showing "pending" forever.

Permission unknown → try once; 403/404 (no checks:write) → remember "no" for
this token and fall back silently to the status alone. Never raises.
"""
from __future__ import annotations

from observability.logging import get_logger
from v2.contracts import app_permissions as _perm

_log = get_logger("squadcode.contract_check_runs")
_no_checks: set = set()   # token fingerprints GitHub refused a check run for

NAME = __import__("branding").CHECK_RUN_NAME   # was "SquadCode contracts"
TITLE = "Couldn't verify"


def enabled() -> bool:
    """default on."""
    return True


def payload(sha: str, summary: str, target_url: str = "", *, conclusion: str = "neutral",
            title: str = TITLE) -> dict:
    """PURE: the Check Run body (neutral "Couldn't verify" unless told otherwise)."""
    body = {
        "name": NAME,
        "head_sha": sha,
        "status": "completed",
        "conclusion": conclusion,
        "output": {
            "title": title,
            "summary": (summary or title)[:65000],
        },
    }
    if target_url:
        body["details_url"] = target_url
    return body


async def post_unknown(*, repo_full: str, sha: str, token: str, summary: str,
                       target_url: str = "", title: str = TITLE) -> bool:
    """POST the neutral Check Run. True = posted. False = not allowed / failed
    (the caller's commit status is the fallback). Never raises. title: contract-clear-verdict
    names the exact call ("Can't verify GET /x (a.py:7)") instead of the generic title."""
    return await post_verdict(repo_full=repo_full, sha=sha, token=token, summary=summary,
                              target_url=target_url, title=title or TITLE)


async def post_verdict(*, repo_full: str, sha: str, token: str, summary: str,
                       target_url: str = "", conclusion: str = "neutral",
                       title: str = TITLE) -> bool:
    """POST a "Squad contracts" Check Run with any conclusion (a re-check that
    now verifies replaces the grey run on that head). Never raises."""
    if not (repo_full and sha and token):
        return False
    perms = _perm.for_token(token)
    if _perm.can_write(perms, "checks") is False or _perm._fp(token) in _no_checks:
        return False
    try:
        import httpx  # noqa: PLC0415
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.post(
                f"https://api.github.com/repos/{repo_full}/check-runs",
                headers={"Authorization": f"token {token}",
                         "Accept": "application/vnd.github+json"},
                json=payload(sha, summary, target_url, conclusion=conclusion, title=title))
        if 200 <= r.status_code < 300:
            return True
        if r.status_code in (403, 404):
            _no_checks.add(_perm._fp(token))
        _log.info("check_run.fallback_status", repo=repo_full, status=r.status_code)
        return False
    except Exception as e:  # noqa: BLE001
        _log.warning("check_run.post_failed", repo=repo_full, error=str(e)[:160])
        return False


__all__ = ["NAME", "TITLE", "enabled", "payload", "post_unknown", "post_verdict"]
