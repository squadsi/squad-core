"""v2/orchestration/pr_contract_gate.py — the cross-repo front↔back contract gate at
PR time (Squad fix #4, 2026-11-16; Alex plan; Acme funnel lessons RC3).

What was wrong: the contract check (route_truth) ran once per PR head while the
other PRs of the SAME request were read at their default branch, its verdict only
painted a GitHub status, and nothing kept the PR from being called ready. The
Acme Main App shipped 11 front→back calls that 404 / 401 (guide-step on V1,
suggest-step-elements straight to the AI service without its key, leads/events,
convert-to-student, opt-in-config, order-bump-event, upsell-event, remove-coupon…)
while every PR said "ready".

What this does, once per request, right before the success gate (finalize_hold):
  1. every PR of the request at its CURRENT head (so a front call to a route the
     back-end PR of the same request adds is served), every sibling repo of the
     project at its default-branch HEAD;
  2. route_truth.judge → each front call (method + path + which service by base URL
     + the server-key header it needs) must be served by the target service;
     only calls the PR adds/changes (or a back-end route the PR removed that a
     front still calls) count — pre-existing breaks are information, not blockers;
  3. a proven mismatch → success-gate blocker contract_mismatch:<project> with a
     plain-language line per call (call, file:line, missing / mismatched route);
     pr_ready_gate then keeps the PR a DRAFT and the card / PR body say why. A PR
     Squad itself flipped ready at creation is converted back to draft. A clean
     re-run clears the blocker.

(default on; "off" = nothing recorded, previous
behaviour). Never raises; never blocks a request (only the PR's draft state).
"""
from __future__ import annotations

import asyncio
import re
from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.pr_contract_gate")

KIND = "contract_mismatch"
BOT_READY_PREFIX = "prg_bot_ready:"
_PR_RE = re.compile(r"github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)")
_MAX_CALLS = 8


def _timeout() -> float:
    """SQ_PR_CONTRACT_GATE_TIMEOUT seconds (default 300) for the joint check."""
    import os  # noqa: PLC0415
    try:
        return max(5.0, float(os.getenv("SQ_PR_CONTRACT_GATE_TIMEOUT") or 300))
    except ValueError as e:
        _log.warning("pr_contract_gate.bad_timeout", error=str(e)[:80])
        return 300.0


def _not_verified(summary: Any) -> str:
    """Commit-status text for an unverified head. route_truth summaries already start with
    "Not verified:" — acmeapp#135 showed "Not verified: Not verified: …" (sq-e2e r3)."""
    s = str(summary or "").strip() or "no call could be checked"
    return (s if s.lower().startswith("not verified") else "Not verified: " + s)[:140]


def _short(repo: str) -> str:
    return str(repo or "").rsplit("/", 1)[-1]


def call_line(v: dict) -> str:
    """PURE. One plain-language line for one broken call."""
    where = str(v.get("file") or "")
    if v.get("line"):
        where += f":{v['line']}"
    call = f"{v.get('method') or ''} {v.get('path') or ''}".strip()
    prod = _short(v.get("producer") or "") or "the back-end"
    why = str(v.get("why") or "")
    if why.startswith("needs the server key header"):
        hdr = why.split("header", 1)[1].split("(", 1)[0].strip()
        what = f"{prod} answers 401 without the server key header {hdr}, which a browser cannot send"
    elif "served before this PR" in why:
        what = f"this change removed or renamed that route on {prod}"
    elif why.startswith("served only as"):
        what = f"{prod} {why.replace('served only as', 'serves that path only as')}"
    else:
        what = f"{prod} has no such route"
    return f"{call} ({where}) — {what}"


def violations_for(res: dict, repo: str) -> list:
    """PURE. The route-truth violations that belong to the PR of 'repo': its own
    front calls, or a back-end route this PR removed that a front still calls."""
    out = []
    r = str(repo or "").lower()
    for v in (res or {}).get("violations") or []:
        if not isinstance(v, dict):
            continue
        if str(v.get("consumer") or "").lower() == r or (
                str(v.get("producer") or "").lower() == r and "served before this PR" in str(v.get("why") or "")):
            out.append(v)
    return out


def detail(vs: list) -> str:
    """PURE. The blocker detail (≤300 chars, the success-gate field cap)."""
    lines = [call_line(v) for v in vs]
    txt = "; ".join(lines[:3])
    if len(lines) > 3:
        txt += f"; and {len(lines) - 3} more"
    return txt[:300]


def _pr_head(url: str) -> str:
    """The PR's current head sha (GitHub read). '' when unknown."""
    m = _PR_RE.search(url or "")
    if not m:
        return ""
    try:
        import httpx  # noqa: PLC0415

        from v2.orchestration.pr_ready_gate import _gh  # noqa: PLC0415
        hdr = _gh(m.group(1))
        if not hdr:
            return ""
        pr = httpx.get(f"https://api.github.com/repos/{m.group(1)}/pulls/{m.group(2)}",
                       headers=hdr, timeout=20).json() or {}
        return str(((pr.get("head") or {}).get("sha")) or "")
    except Exception as e:  # noqa: BLE001
        _log.warning("pr_contract_gate.head_failed", error=type(e).__name__)
        return ""


def to_draft(url: str, *, http: Any = None) -> bool:
    """Convert a PR Squad itself marked ready back to draft (a proven broken call).
    Never touches merged / closed / already-draft PRs. Never raises."""
    m = _PR_RE.search(url or "")
    if not m:
        return False
    try:
        if http is None:
            import httpx as http  # noqa: PLC0415
        from v2.orchestration.pr_ready_gate import _gh  # noqa: PLC0415
        hdr = _gh(m.group(1))
        if not hdr:
            return False
        pr = http.get(f"https://api.github.com/repos/{m.group(1)}/pulls/{m.group(2)}",
                      headers=hdr, timeout=20).json() or {}
        if pr.get("merged") or pr.get("state") != "open" or pr.get("draft") or not pr.get("node_id"):
            return False
        q = ("mutation($id: ID!) { convertPullRequestToDraft(input: {pullRequestId: $id}) "
             "{ pullRequest { isDraft } } }")
        http.post("https://api.github.com/graphql", headers=hdr,
                  json={"query": q, "variables": {"id": pr["node_id"]}}, timeout=20)
        return True
    except Exception as e:  # noqa: BLE001
        _log.warning("pr_contract_gate.to_draft_failed", error=type(e).__name__)
        return False


def _lang_of(url: str, repo: str) -> str:
    """The PR's language for the status line. 'en' when unknown. Never raises."""
    try:
        from v2.contracts import clear_verdict as _cv  # noqa: PLC0415
        from v2.epics.merge_watch import _token_for  # noqa: PLC0415
        return _cv.pr_lang(url, _token_for(repo) or "")
    except Exception as e:  # noqa: BLE001
        _log.debug("pr_contract_gate.lang_failed", error=type(e).__name__)
        return "en"


async def _post_status(repo: str, sha: str, text: str, url: str, state: str = "failure") -> None:
    """The joint verdict on the PR head (squadcode/contract-compliance) — it supersedes the
    per-head check, which read the request's other PRs at their default branch."""
    try:
        from v2.contracts.contract_status import post_commit_status  # noqa: PLC0415
        from v2.epics.merge_watch import _token_for  # noqa: PLC0415
        tok = await asyncio.to_thread(_token_for, repo) or ""
        if tok and sha:
            await post_commit_status(repo_full=repo, sha=sha, ok=state == "success", description=text[:140],
                                     github_token=tok, target_url=url, state=state)
    except Exception as e:  # noqa: BLE001
        _log.warning("pr_contract_gate.status_failed", error=type(e).__name__)


async def _post_check(repo: str, sha: str, res: dict, url: str, verdict: str) -> None:
    """the joint verdict is also the "Squad contracts" check run, so a
    verified request no longer keeps the grey per-head run next to a green status."""
    try:
        from v2.contracts import check_runs as _cr  # noqa: PLC0415
        from v2.contracts import clear_verdict as _cv  # noqa: PLC0415
        from v2.contracts import route_truth as _rt  # noqa: PLC0415
        from v2.epics.merge_watch import _token_for  # noqa: PLC0415
        if not _cv.enabled():
            return
        tok = await asyncio.to_thread(_token_for, repo) or ""
        if not (tok and sha):
            return
        lang = await asyncio.to_thread(_cv.pr_lang, url, tok)
        await _cr.post_verdict(repo_full=repo, sha=sha, token=tok, target_url=url,
                               summary=_cv.summary(verdict, res, _rt.detail_markdown(res), lang),
                               conclusion={"holds": "success", "violated": "failure"}.get(verdict, "neutral"),
                               title=_cv.title(verdict, res, lang))
    except Exception as e:  # noqa: BLE001
        _log.warning("pr_contract_gate.check_failed", error=type(e).__name__)


async def run(*, spec_id: str, ms_results: Optional[list], get_spec: Optional[Callable] = None,
              update_spec: Optional[Callable] = None, evaluate: Optional[Callable] = None,
              head: Optional[Callable] = None, draft: Optional[Callable] = None,
              post_status: Optional[Callable] = None, **_kw) -> Optional[dict]:
    """Run the joint contract check over every PR of the request and record / clear
    the contract_mismatch blocker per project. None when off / no PR. Never raises."""
    try:
        from v2.contracts import route_auth as _ra  # noqa: PLC0415
        from v2.contracts import route_truth as _rt  # noqa: PLC0415
        from v2.orchestration import success_gate as sg  # noqa: PLC0415
        if not spec_id:
            return None
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        spec = get_spec(spec_id) or {}
        if not _ra.enabled(str(spec.get("tenant_id") or "")) or _rt.mode() != "on":
            return None
        prs = sg.prs_from_results(ms_results)
        if not prs:
            return None
        targets = []
        for p in prs:
            sha = await asyncio.to_thread(head or _pr_head, p["url"])
            if sha and p.get("project_id"):
                targets.append({"project_id": p["project_id"], "sha": sha, "target_url": p["url"]})
        if not targets:
            return None
        try:   # bounded: a slow fetch never delays the result card (unknown = no blocker)
            res = await asyncio.wait_for((evaluate or _rt.evaluate_for_targets)(spec_id=spec_id, pr_targets=targets),
                                         timeout=_timeout())
        except asyncio.TimeoutError:
            _log.warning("pr_contract_gate.timeout", spec_id=spec_id[:16], prs=len(targets))
            return None
        an = sg._analysis(spec)
        out = {"verdict": res.get("verdict"), "checked": res.get("checked", 0), "held": [], "lines": {}}
        for t in targets:
            m = _PR_RE.search(t["target_url"])
            repo = m.group(1) if m else ""
            vs = violations_for(res, repo)
            if not vs:
                if an.get(sg.blocker_key(KIND, t["project_id"])):
                    sg.clear_blocker(spec_id, KIND, t["project_id"], update_spec=update_spec)
                from v2.contracts import pr_scope as _ps  # noqa: PLC0415
                if _ps.enabled():   # this PR's own calls decide its check
                    mine = _ps.for_repo(res, repo)
                    ok = mine.get("verdict") == _rt.VERIFIED
                    v = "holds" if ok else "unverified"
                    await (post_status or _post_status)(repo, t["sha"], _ps.title(v, mine, await asyncio.to_thread(
                        _lang_of, t["target_url"], repo) if post_status is None else "ar"),
                        t["target_url"], "success" if ok else "pending")
                    if post_status is None:
                        await _post_check(repo, t["sha"], mine, t["target_url"], v)
                    continue
                ok = res.get("verdict") == _rt.VERIFIED
                await (post_status or _post_status)(
                    repo, t["sha"], "Cross-project calls verified (every PR of this request)" if ok
                    else _not_verified(res.get("summary")),
                    t["target_url"], "success" if ok else "pending")
                if post_status is None:
                    await _post_check(repo, t["sha"], res, t["target_url"], "holds" if ok else "unverified")
                continue
            d = detail(vs)
            calls = [{k: v.get(k) for k in ("method", "path", "file", "line", "producer", "why")}
                     for v in vs[:_MAX_CALLS]]
            sg.record_blocker(spec_id, KIND, t["project_id"], d, update_spec=update_spec,
                              extra={"calls": calls, "pr": t["target_url"], "n": len(vs)})
            out["held"].append(t["target_url"])
            out["lines"][t["target_url"]] = [call_line(v) for v in vs[:_MAX_CALLS]]
            if an.get(BOT_READY_PREFIX + t["project_id"]):
                await asyncio.to_thread(draft or to_draft, t["target_url"])
            from v2.contracts import pr_scope as _ps  # noqa: PLC0415
            await (post_status or _post_status)(
                repo, t["sha"], (_ps.title("violated", {}, await asyncio.to_thread(_lang_of, t["target_url"], repo))
                                 if (_ps.enabled() and post_status is None) else "Contract broken: " + d),
                t["target_url"])
            if post_status is None:
                await _post_check(repo, t["sha"], {**res, "violations": vs}, t["target_url"], "violated")
        _log.info("pr_contract_gate.verdict", spec_id=spec_id[:16], verdict=res.get("verdict"),
                  checked=res.get("checked", 0), prs=len(targets), held=len(out["held"]),
                  calls=[x for v in out["lines"].values() for x in v][:6])
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("pr_contract_gate.failed", spec_id=(spec_id or "")[:16], error=f"{type(e).__name__}: {e}"[:200])
        return None


__all__ = ["KIND", "BOT_READY_PREFIX", "call_line", "violations_for", "detail", "to_draft", "run"]
