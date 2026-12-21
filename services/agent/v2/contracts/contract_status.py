"""Contract-compliance GitHub status check — the verdict, as information.

Founder directive 2026-07-13: "مخالفة العقد ممنوع — حط احمر". The safe
fail-closed: when a spec's cross-project contract is still violated after the
bounded enforce-repair, we do NOT dead-end the spec in the finalize (the old
strict early-return did that and caused the EXECUTING_PARALLEL limbo zombie
disaster). Instead we open the PRs as normal and post a FAILING commit status
`squadcode/contract-compliance` on every PR the spec produced: the customer
sees the verdict (a red check) on the PR, never a silently-green broken
feature, and the pipeline never limbos. The status is INFORMATION ONLY —
Squad never configures branch protection / required checks on a customer
repo (owner decision 2026-10-22: what may merge is the customer's call). A RED
merge is answered by the merge-time alert in the session thread (merge_guard).

Why status-on-every-PR (not per-party): a broken treaty between two repos means
NEITHER side may merge alone (a green backend + red frontend that call
mismatched endpoints is still a 404). One spec = one feature = one verdict.

Everything here is best-effort and never raises: a status-write failure must
never break finalize (I1). The write is
(default ON) as an operational kill-switch, not a shadow gate.
"""
from __future__ import annotations

from observability.logging import get_logger
from v2.contracts import verdict as _v3

_log_cs = get_logger("squadcode.contract_status")

CONTEXT = __import__("branding").STATUS_CONTEXT   # was squadcode/contract-compliance
_TRUTHY = {"1", "true", "on", "yes", "enabled"}


def status_check_enabled() -> bool:
    """Kill-switch, default ON. Operators can disable the write without a
    revert if it ever misbehaves; it is NOT a shadow flag."""
    return True


# PROVEN cross-project mismatches — a real RED that must block the merge.
#   `route_not_served` (2026-09-06): a consumer call resolved to NO served route.
#   `enforce_crashed`: the treaty repair itself raised. `finalize_divergence`:
#   the diff-vs-diff finalize gate saw producer↔consumer drift.
# ONE taxonomy (v2/contracts/verdict.py): this legacy name keeps the flag-off
# set; the live set is `_v3.status_proven_reasons()` (tri-state on → the
# unified DRIFT_REASONS, where `enforce_crashed` is UNKNOWN, not proof).
_PROVEN_REASONS = set(_v3.LEGACY_STATUS_PROVEN)
# "the extractor could not RESOLVE a route" — this is NOT a proven violation,
# it is "can't see". The engine's own rule (finalize_gate._UNBUILT_REASONS
# deliberately EXCLUDES it; fable: "can't see ≠ violation") must hold HERE too, or
# a correctly-built contract whose route the static extractor can't resolve gets
# falsely posted as "Contract violated" and blocks a valid merge. Two can't-see
# reasons: producer-side `producer_unverifiable`, and the STEP-C residual
# `unverifiable` (param-only / no-facts / unresolved constant / a consumer call
# the extractor can't statically resolve — e.g. a refactored call built from a
# path constant + params object; found 2026-10-19, Example spec_074ba33c, where
# the Panel consumer DID call the endpoint but the residual was mislabeled
# "violated"). Producer-side `producer_unverifiable` is ALWAYS can't-see; the
# STEP-C residual `unverifiable` value is folded in via _unverifiable_reasons()
# ONLY when the flag is on, so flag=off stays byte-identical legacy everywhere
# the set is read.
_UNVERIFIABLE_REASONS = {"producer_unverifiable"}


def _unverifiable_reasons() -> set:
    """Reasons meaning 'can't see' — NOT a proven break. `producer_unverifiable`
    always; the STEP-C residual `unverifiable` reason (param-only / no-facts /
    unresolved constant / a consumer call the static extractor can't resolve)
    ONLY when contract-residual-reason-gate is on (default). flag=off → base
    set → byte-identical legacy at every read site (escalation AND the line-~106
    UNVERIFIED match AND _describe)."""
    return _UNVERIFIABLE_REASONS | {"unverifiable"}
_VERIFIED_HOLDS, _VIOLATED, _UNVERIFIED = "holds", "violated", "unverified"


def contract_verdict(enforce_result: dict | None, audit_catches: list | None,
                     finalize_diverged: bool = False) -> str:
    """PURE 3-state: 'holds' | 'violated' | 'unverified'.
      * violated  — a PROVEN cross-project mismatch (residual drift after repair,
                    a blocking audit/residual reason, or a finalize-gate divergence).
      * unverified — no proven mismatch, but the producer route could not be
                    resolved (can't-see). NOT a violation.
      * holds     — the treaty holds on all sides."""
    er = enforce_result or {}
    return _tristate_verdict(er, audit_catches, finalize_diverged)


def _tristate_verdict(er: dict, audit_catches: list | None, finalize_diverged: bool) -> str:
    """PROVEN_DRIFT ('violated') only on a reason in the
    unified DRIFT_REASONS; any other negative signal (can't-see, checker error,
    unknown reason) is UNKNOWN ('unverified'); else PROVEN_MATCH ('holds').
    A finalize-gate divergence counts as proof unless EVERY finalize-gate catch
    it produced is a can't-see reason (e.g. producer routes unavailable)."""
    from v2.contracts.checker import decide  # noqa: PLC0415  (the single decision)
    return decide(er, audit_catches, finalize_diverged)


def contracts_ok(enforce_result: dict | None, audit_catches: list | None,
                 finalize_diverged: bool = False) -> bool:
    """The single spec-level verdict (merge block = not ok). RED (False) ONLY on a
    PROVEN cross-project mismatch.

    UNVERIFIED (can't see): on (default) it NEVER
    blocks — it is posted as a neutral "Couldn't verify" status. With the
    tri-state off (legacy) it blocks unless contract-soft-unverified is on;
    that legacy flag defaults OFF (the old docstring here said "on (default)",
    contradicting the code — fixed 2026-10-21)."""
    v = contract_verdict(enforce_result, audit_catches, finalize_diverged)
    if v == _VIOLATED:
        return False
    if v == _UNVERIFIED:
        return True
    return True


def _describe(verdict: str, enforce_result: dict | None,
              audit_catches: list | None) -> str:
    """ALWAYS a concrete, human reason — never an empty or tautological
    'Contract violated: contract violation'."""
    if verdict == _VERIFIED_HOLDS:
        return "Cross-project contract holds on all sides."
    er = enforce_result or {}
    # name the endpoint + what differs per contract
    # ("Contract UNVERIFIED (2), don't merge: GET /api/short-courses: client call
    # not found; …") instead of a bare "violation". "" (no row carries an
    # endpoint, or flag off) → the legacy wording below.
    from v2.contracts import drift_explain as _dx  # noqa: PLC0415
    _rows = list(er.get("residual") or []) if er.get("resolved") is False else []
    _rich = _dx.status_description(verdict, _rows + list(audit_catches or []))
    if _rich:
        return _rich
    all_reasons = sorted({(c or {}).get("reason") for c in (audit_catches or [])
                          if (c or {}).get("reason")}
                         | {(r or {}).get("reason") for r in (er.get("residual") or [])
                            if (r or {}).get("reason")})
    if verdict == _UNVERIFIED:
        rs = "+".join(r for r in all_reasons if r) or "no extractable evidence"
        return _v3.neutral_description(rs)
    if verdict == _UNVERIFIED:
        rs = "+".join(r for r in all_reasons if r in _unverifiable_reasons()) or "producer_unverifiable"
        # A `no_facts` residual is NOT "route not resolvable": the party changed
        # code but emitted no extractable endpoint, so we could not CONFIRM the
        # endpoint was built (possibly-unbuilt), distinct from a dynamic/constant
        # route we statically can't resolve. Never imply "proven fine".
        if any((r or {}).get("no_facts") for r in (er.get("residual") or [])):
            # Kept short so the honest tail survives the 140-cap even for the
            # longest `rs` (producer_unverifiable+unverifiable).
            return (f"Contract UNVERIFIED ({rs}): no extractable endpoint; "
                    f"couldn't confirm built — not a proven violation.")[:140]
        return (f"Contract UNVERIFIED ({rs}): route not statically resolvable "
                f"(no live probe) — not a proven violation.")[:140]
    # violated — list the concrete signals; never fall back to a tautology.
    n_res = len(er.get("residual") or [])
    parts = []
    if n_res:
        parts.append(f"{n_res} residual endpoint drift after repair")
    proven = [r for r in all_reasons if r in _v3.status_proven_reasons()]
    if proven:
        parts.append("+".join(proven))
    detail = "; ".join(parts) or ("+".join(all_reasons) if all_reasons else "unmet cross-project contract")
    return f"Contract drift: {detail}."[:140]


def _clear_on() -> bool:
    from v2.contracts import clear_verdict as _cv  # noqa: PLC0415
    return _cv.enabled()


def build_pr_targets(milestones_per_project: dict | None) -> list[dict]:
    """Collect one status target per distinct delivered commit from the
    finalize's project→milestones map: {project_id, sha, target_url}. Skips
    milestones with no commit sha. Dedupes on (project_id, sha)."""
    targets: list[dict] = []
    seen: set = set()
    for pid, ms_list in (milestones_per_project or {}).items():
        for ms in (ms_list or []):
            sha = (ms.get("commit_sha") or "").strip() if isinstance(ms, dict) else ""
            if not sha:
                continue
            key = (pid, sha)
            if key in seen:
                continue
            seen.add(key)
            targets.append({
                "project_id": pid,
                "sha": sha,
                "target_url": (ms.get("pr_url") or "") if isinstance(ms, dict) else "",
            })
    return targets


async def post_commit_status(
    *, repo_full: str, sha: str, ok: bool, description: str,
    github_token: str, target_url: str = "", context: str = CONTEXT,
    state: str = "",
) -> bool:
    """POST one commit status to GitHub. Returns True on 2xx, False otherwise.
    Never raises. Explicit `state` (pending/success/failure/error) wins;
    otherwise `ok` → 'success' else 'failure'."""
    if not (repo_full and sha and github_token):
        return False
    import httpx  # noqa: PLC0415
    _state = state or ("success" if ok else "failure")
    payload = {
        "state": _state,
        "context": context,
        "description": (description or "")[:140],
    }
    if target_url:
        payload["target_url"] = target_url
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.post(
                f"https://api.github.com/repos/{repo_full}/statuses/{sha}",
                headers={"Authorization": f"token {github_token}",
                         "Accept": "application/vnd.github.v3+json"},
                json=payload,
            )
        return 200 <= r.status_code < 300
    except Exception as _e:
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("squadcode.contract_status").debug(
            "commit status post failed for %s@%s: %s",
            repo_full, (sha or "")[:10], _e)
        return False


async def _route_truth(spec_id: str, pr_targets: list, legacy: str, log=None,
                       fresh: bool = False) -> tuple:
    """(route-truth result, final 3-state or None when the check is off/shadow).
    `fresh` (an explicit re-check) bypasses the once-per-head cache. Never raises."""
    from v2.contracts import route_truth as _rtm  # noqa: PLC0415
    m = _rtm.mode()
    if m == "off":
        return {}, None
    res = await _rtm.evaluate_for_targets(spec_id=spec_id, pr_targets=pr_targets or [],
                                          use_cache=not fresh)
    final = _rtm.combine(legacy, res)
    if log:
        log("route-truth: %s (checked %s, legacy %s -> %s)%s" % (
            res.get("verdict"), res.get("checked"), legacy, final,
            "" if m == "on" else " [shadow]"))
    return res, (final if m == "on" else None)


async def publish_pending_statuses(
    *, pr_targets: list[dict], resolve_repo_token, log=None,
) -> dict:
    """PENDING-FIRST (risk #7, 2026-07-22): post a `pending` contract-compliance
    status on every PR head BEFORE verification runs. If the worker then crashes
    (or an exception fires) before the final verdict is posted, GitHub keeps the
    pending status → with the context marked required, the merge stays BLOCKED
    (fail-closed). 'no status' would otherwise read as 'allowed'. Best-effort;
    never raises."""
    written = 0
    seen: set = set()
    for tgt in (pr_targets or []):
        sha = (tgt.get("sha") or "").strip()
        if not sha or sha in seen:
            continue
        repo_full = (tgt.get("repo_full") or "").strip()
        token = (tgt.get("github_token") or "").strip()
        if not (repo_full and token) and resolve_repo_token is not None:
            try:
                repo_full, token = await resolve_repo_token(tgt.get("project_id"))
            except Exception as _e:
                if log:
                    log("contract-status pending: repo/token resolve failed: %s" % _e)
                continue
        if not (repo_full and token):
            continue
        if await post_commit_status(
                repo_full=repo_full, sha=sha, ok=False,
                description="Verifying cross-project contract…",
                github_token=token, target_url=tgt.get("target_url") or "",
                state="pending"):
            written += 1
        seen.add(sha)
    if log and written:
        log("contract-status: %s PENDING check(s) posted (verifying)" % written)
    return {"ok": True, "written": written, "state": "pending"}


async def publish_spec_contract_statuses(
    *,
    pr_targets: list[dict],
    enforce_result: dict | None,
    audit_catches: list | None,
    resolve_repo_token,
    log=None,
    finalize_diverged: bool = False,
    finalize_reason: str = "",
    spec_id: str = "",
    all_check_runs: bool = False,
    pre_pr: bool = False,
) -> dict:
    """Post the contract-compliance status on every PR the spec produced.

    2026-10-29 (route truth, v2/contracts/route_truth.py): GREEN additionally needs
    the REAL routes verified on both sides from the code at the PR heads. A proven
    route mismatch is RED even when the treaty engine saw nothing; anything the
    route check can't determine is posted NEUTRAL ("Not verified", state pending +
    a neutral check run) — never success.

    `pr_targets`: [{project_id, repo_full?, sha, target_url?}, ...] — one per
    distinct PR head. `resolve_repo_token(project_id) -> (repo_full, token)` is
    awaited when a target omits repo_full/token (finalize passes the pipeline's
    `_resolve_repo_full_and_token`). Best-effort; never raises.

    `pre_pr` (finalize capture, BEFORE the PR exists): with route truth on and
    route-truth-once on, nothing is posted here — the `pending` already on
    the commits stays and repost_contract_status_on_head posts the one verdict
    on the PR head (the pre-PR route scan had no PR scope and was always
    superseded; 2026-11-02).

    Returns {"ok": bool, "written": n, "state": "success"|"failure"|"skipped"|"deferred"}.
    """
    if pre_pr:
        from v2.contracts import route_truth as _rto  # noqa: PLC0415
        if _rto.mode() == "on":
            _log_cs.info("route_truth.deferred_to_pr_head", spec_id=(spec_id or "")[:24],
                         targets=len(pr_targets or []))
            if log:
                log("route-truth: deferred to the PR head (one check per head)")
            return {"ok": True, "written": 0, "state": "deferred"}
    verdict = contract_verdict(enforce_result, audit_catches, finalize_diverged)
    ok = contracts_ok(enforce_result, audit_catches, finalize_diverged)
    desc = _describe(verdict, enforce_result, audit_catches)
    legacy_verdict = verdict
    rt_res, rt_state = await _route_truth(spec_id, pr_targets, verdict, log, fresh=all_check_runs)
    if rt_state is not None:
        verdict = rt_state
        ok = verdict != _VIOLATED
        if verdict == _VIOLATED and rt_res.get("verdict") == "violated":
            desc = rt_res.get("summary") or desc
        elif verdict == _UNVERIFIED:
            desc = (rt_res.get("summary") if rt_res.get("verdict") != "verified" else "") or (
                "Not verified: " + desc)[:140]
        elif verdict == _VERIFIED_HOLDS and rt_res.get("no_cross") and _clear_on():
            desc = rt_res.get("summary") or desc       # «No cross-repo calls changed.»
    # Tri-state UNKNOWN → neutral: commit statuses have no "neutral" state, so it
    # is posted as `success` titled "Couldn't verify" — never `failure`.
    if verdict == _VIOLATED and finalize_diverged and not (enforce_result or {}).get("residual"):
        desc = ("Contract drift: producer/consumer endpoints diverge (detected at "
                "finalize); not auto-resolved — align both sides.")[:140]
        if (finalize_reason or "").strip():
            # The finalize gate's own reason (e.g. a contract whose producer
            # party resolves to no todo) beats the generic divergence text.
            desc = ("Contract drift: " + finalize_reason.strip() + ".")[:140]
    written = 0
    seen: set = set()
    for tgt in (pr_targets or []):
        sha = (tgt.get("sha") or "").strip()
        if not sha or sha in seen:
            continue
        repo_full = (tgt.get("repo_full") or "").strip()
        token = (tgt.get("github_token") or "").strip()
        if not (repo_full and token) and resolve_repo_token is not None:
            try:
                repo_full, token = await resolve_repo_token(tgt.get("project_id"))
            except Exception as _e:
                if log:
                    log("contract-status: repo/token resolve failed for %s: %s"
                        % (tgt.get("project_id"), _e))
                continue
        if not (repo_full and token):
            continue
        _desc = desc
        _full = _desc
        from v2.contracts import pr_scope as _ps  # noqa: PLC0415
        if rt_state is not None and rt_res and _clear_on() and _ps.enabled():
            # this PR's own rows only, in its language; never the request-wide dump.
            from v2.contracts import check_runs as _cr  # noqa: PLC0415
            from v2.contracts import clear_verdict as _cv  # noqa: PLC0415
            from v2.contracts import route_truth as _rtm  # noqa: PLC0415
            _mine = _ps.for_repo(rt_res, repo_full)
            _v = _rtm.combine(legacy_verdict, _mine)
            if _v == _UNVERIFIED and _mine.get("verdict") == _rtm.VERIFIED:
                _v = _VERIFIED_HOLDS     # the real routes decide; a treaty "no evidence" is not this PR's unknown
            _lang = _cv.pr_lang(tgt.get("target_url") or "", token)
            _title = _ps.title(_v, _mine, _lang)
            _kw = dict(repo_full=repo_full, sha=sha, token=token, target_url=tgt.get("target_url") or "",
                       summary=_ps.summary(_v, _mine, _lang), title=_title)
            if _v == _UNVERIFIED:
                await _cr.post_unknown(**_kw)
            else:
                await _cr.post_verdict(**_kw, conclusion="success" if _v == _VERIFIED_HOLDS else "failure")
            wrote = await post_commit_status(
                repo_full=repo_full, sha=sha, ok=_v != _VIOLATED,
                description=_title if _lang == "ar" else (_mine.get("summary") or _title),
                github_token=token, target_url=tgt.get("target_url") or "",
                state=("pending" if _v == _UNVERIFIED else ""))
            seen.add(sha)
            if wrote:
                written += 1
            continue
        if rt_res:
            # The status line is capped at 140 chars; the check run carries the whole
            # report: every untied call with file:line and WHY (2026-11-01).
            from v2.contracts import route_truth as _rtd  # noqa: PLC0415
            _full = _desc + "\n\n" + _rtd.detail_markdown(rt_res)
        if rt_state is not None and _clear_on():
            # every verdict is the check run (a green one replaces an earlier
            # grey run on this head); neutral only when Squad can't decide, titled with the exact call.
            from v2.contracts import check_runs as _cr  # noqa: PLC0415
            from v2.contracts import clear_verdict as _cv  # noqa: PLC0415
            _lang = _cv.pr_lang(tgt.get("target_url") or "", token)
            _kw = dict(repo_full=repo_full, sha=sha, token=token, target_url=tgt.get("target_url") or "",
                       summary=_cv.summary(verdict, rt_res, _full, _lang), title=_cv.title(verdict, rt_res, _lang))
            if verdict == _UNVERIFIED:
                await _cr.post_unknown(**_kw)
            else:
                await _cr.post_verdict(**_kw, conclusion="success" if verdict == _VERIFIED_HOLDS else "failure")
        elif verdict == _UNVERIFIED:
            from v2.contracts import check_runs as _cr  # noqa: PLC0415  neutral Check Run
            await _cr.post_unknown(repo_full=repo_full, sha=sha, token=token, summary=_full,
                                   target_url=tgt.get("target_url") or "")
        elif all_check_runs:
            # A re-check (check_run 'rerequested'): replace the grey run on this head.
            from v2.contracts import check_runs as _cr  # noqa: PLC0415
            await _cr.post_verdict(
                repo_full=repo_full, sha=sha, token=token, summary=_full,
                target_url=tgt.get("target_url") or "",
                conclusion="success" if verdict == _VERIFIED_HOLDS else "failure",
                title="Contract verified" if verdict == _VERIFIED_HOLDS else "Contract violated")
        wrote = await post_commit_status(
            repo_full=repo_full, sha=sha, ok=ok, description=_desc,
            github_token=token, target_url=tgt.get("target_url") or "",
            state=("pending" if verdict == _UNVERIFIED and rt_state is not None else ""))
        seen.add(sha)
        if wrote:
            written += 1
    if log and written:
        log("contract-status: wrote %s %s check(s) for the spec"
            % (written, {_VIOLATED: "RED", _UNVERIFIED: "NOT-VERIFIED"}.get(verdict, "GREEN")))
    return {"ok": ok, "written": written,
            "state": "success" if ok else "failure",
            "verdict": _v3.FROM_LEGACY.get(verdict, _v3.Verdict.UNKNOWN).value,
            "description": desc, "route_truth": rt_res or {}}
