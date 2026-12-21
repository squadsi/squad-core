"""v2/orchestration/finalize_contracts.py — finalize-time contract helpers that
keep the god-module (`spec_pipeline_v2.py`) from growing.

2026-09-06 (spec_274c27704 / spec_8d937e67519 / spec_5bc72e4836e):
  * `dag_mark_todo_failed` — a DAG-parallel todo that ends NOT ok ends
    `failed` (before, its rejected commit was pushed + flipped `complete`).
  * `collect_finalize_todo_diffs` — the per-todo diff join, shared by the
    contract gate and the zero-contract pass.
  * `atlas_producer_routes_lookup` — what a producer project already serves,
    so a contract whose producer delivered no diff is judged against reality.
  * `zero_contract_route_pass` — single-project specs get the consumer→producer
    route-existence check with the pool widened to the tenant's projects, and
    a RED contract-compliance status on a `route_not_served` catch.
All best-effort: never raise, never block the spec (I1).
"""
from __future__ import annotations

from observability.logging import get_logger

_log = get_logger("squadcode.finalize_contracts")


def dag_mark_todo_failed(todo_id: str, todo_result: dict, error_override: str = "") -> None:
    """DAG-parallel mirror of the serial exhausted-path terminal write
    (`_after_todo_pipeline_result_v2`): every milestone of a todo that ended
    NOT ok is written `failed` with the todo's error — INCLUDING one a prior
    attempt (or a sweeper) flipped `complete`, because the todo as a whole
    was rejected (2026-09-06 spec_274c27704: route_lock rejected attempt 1,
    the redo exhausted with 0 file changes, the push block pushed the
    rejected commit and wrote `complete`, the zombie sweeper opened v1API PR
    #275 for it and finalize reconciled the todo to ok). Cancelled/skipped
    rows are left alone. No-op for an ok todo. Never raises."""
    try:
        if todo_result.get("ok") or not todo_result.get("milestones"):
            return
        from v2.spec import list_milestones_for_todo, update_milestone_status  # noqa: PLC0415
        # SISA follow-up (deferred by exhaustion_error.py, 2026-09-23): the DAG
        # path collapsed an empty final error to the literal "exhausted retries"
        # → classifies "unknown", discarding a real cause an earlier attempt
        # produced. The caller now passes the recovered error (via
        # exhaustion_error over the cross-attempt stash); prefer it. Pure/safe:
        # only turns a blind 'unknown' into a real cause, never the reverse.
        err = ((error_override or "").strip() or todo_result.get("error") or "exhausted retries")[:500]
        n = 0
        for m in list_milestones_for_todo(todo_id) or []:
            if (m.get("status") or "").lower() in {"cancelled", "skipped"}:
                continue
            # 2026-09-28 (founder invariant: only the customer or the zombie sweep
            # may end a task): a milestone PARKED awaiting the customer's answer
            # (data.awaiting_user_input) must NEVER be auto-failed — that killed the
            # spec + orphaned the answer, spawning a fresh mis-routed spec.
            _md = m.get("data")
            if isinstance(_md, str):
                try:
                    import json as _json  # noqa: PLC0415
                    _md = _json.loads(_md)
                except Exception as _pe:  # noqa: BLE001
                    _log.debug("dag_mark_parked_data_parse_skip", error=str(_pe)[:80])
                    _md = {}
            if isinstance(_md, dict) and _md.get("awaiting_user_input"):
                continue
            update_milestone_status(m.get("id"), "failed", error=err)
            n += 1
        _log.warning("dag_todo_not_ok_marked_failed",
                     todo_id=(todo_id or "")[:14], milestones=n)
    except Exception as e:  # noqa: BLE001
        _log.warning("dag_todo_not_ok_mark_failed_error",
                     todo_id=(todo_id or "")[:14], error=str(e)[:200])


def tenant_and_workspace(session) -> tuple[str, str]:
    """(tenant_id, workspace_id) of the finalize session — the registry
    lookups are scoped by both (2026-09-06 audit, finalize-registry)."""
    if not isinstance(session, dict):
        return "", ""
    return (str(session.get("tenant_id") or ""), str(session.get("workspace_id") or ""))


# A milestone in one of these states left nothing running: its work was reset or
# never accepted, so its diff must never stand as proof the route was built.
_REJECTED_MILESTONE_STATUSES = frozenset({"failed", "cancelled", "canceled"})


def iter_finalize_milestones(completed_todos, milestones_per_project) -> list[tuple[int, str, dict]]:
    """EVERY milestone finalize knows about, as (todo_idx, todo_id, ms), in
    completion order: first every milestone of every completed todo (the
    `v2.completed_todos` ledger — INCLUDING branch-less ones: a no-diff
    producer, a verified no-op, a failed attempt), then any milestone of
    the delivered map (`milestones_per_project`) not already seen.

    2026-09-06 audit (finalize-registry): the contract gate built its
    todo→project map and the idx→todo_id map ONLY from the delivered map,
    which the finalize push loop fills with milestones that have a branch.
    A first-on-project producer todo whose executor made no file change has
    no branch → it was absent from the map → the verifier could not bind the
    contract's producer party to any todo and failed
    `producer_party_resolved` ("nobody builds it") even though the atlas
    could prove the route is served. A `todo_idx` missing on the milestone
    (the failure-dict shape) falls back to the todo result's `idx`."""
    out: list[tuple[int, str, dict]] = []
    seen: set = set()

    def _take(ms, fb_idx, fb_id) -> None:
        if not isinstance(ms, dict) or id(ms) in seen:
            return
        t_idx = ms.get("todo_idx")
        if t_idx is None:
            t_idx = fb_idx
        if t_idx is None:
            return
        try:
            t_idx = int(t_idx)
        except (TypeError, ValueError) as e:
            _log.debug("finalize_milestone_bad_todo_idx", todo_idx=str(t_idx)[:20],
                       error=str(e)[:80])
            return
        seen.add(id(ms))
        out.append((t_idx, str(ms.get("todo_id") or fb_id or ""), ms))

    for tr in (completed_todos or []):
        if not isinstance(tr, dict):
            continue
        for ms in (tr.get("milestones") or []):
            _take(ms, tr.get("idx"), tr.get("todo_id") or "")
    for ms_list in (milestones_per_project or {}).values():
        for ms in (ms_list or []):
            _take(ms, None, "")
    return out


def finalize_todo_index(completed_todos, milestones_per_project) -> dict[int, str]:
    """idx → stable todo_id for `resolve_contract_todo_ids`, built from EVERY
    milestone (see `iter_finalize_milestones`) so a branch-less producer todo
    still resolves its contract party. Later milestones of the same idx win."""
    out: dict[int, str] = {}
    for t_idx, t_id, _ms in iter_finalize_milestones(completed_todos, milestones_per_project):
        if t_id:
            out[t_idx] = t_id
    return out


def collect_finalize_todo_diffs(
    milestones_per_project: dict, all_projects: dict, completed_todos=None,
) -> tuple[dict, dict]:
    """Per-todo diffs + per-todo projects from the accumulated milestone
    results, keyed by BOTH todo_id (the verifier's _lookup tries it first)
    and todo_idx (fallback for any unresolved party) so the join is robust.

    With `completed_todos` (the pipeline passes `v2.completed_todos`), the
    todo→project map covers EVERY milestone of every completed todo — not
    only the delivered (branch-bearing) ones — so a no-diff producer is
    BOUND to its project and judged via the atlas lookup
    (`_judge_producer_without_diff`) instead of failing
    `producer_party_resolved`. Superseded attempts are deduped: only the
    LATEST milestone per (todo, project) contributes `diff_per_file`, so a
    rejected attempt's diff never merges over the retry that replaced it
    (mirrors the finalize rollup's `_latest_ms`). Without `completed_todos`
    the delivered map alone is used (legacy callers / tests)."""
    todo_diffs: dict = {}
    todo_projects: dict = {}
    rows = iter_finalize_milestones(completed_todos, milestones_per_project)
    latest: dict[tuple, int] = {}          # (todo key, project) → row position
    for pos, (t_idx, t_id, ms) in enumerate(rows):
        latest[((t_id or t_idx), ms.get("project_id") or "")] = pos
    for pos, (t_idx, t_id, ms) in enumerate(rows):
        proj = (all_projects or {}).get(ms.get("project_id") or "") or {}
        diffs = ms.get("diff_per_file") or {}
        if not isinstance(diffs, dict):
            diffs = {}
        is_latest = latest.get(((t_id or t_idx), ms.get("project_id") or "")) == pos
        # A REJECTED attempt's diff is not evidence the endpoint was built: the
        # milestone failed, its commit was reset, and nothing it wrote runs. The
        # PROJECT binding still stands (so the party resolves and the atlas
        # lookup judges it) — only the diff is withheld (2026-09-06 hunt).
        if (ms.get("status") or "").lower() in _REJECTED_MILESTONE_STATUSES:
            diffs = {}
        for k in ([t_id] if t_id else []) + [t_idx]:   # stamp under both keys
            todo_projects[k] = proj
            todo_diffs.setdefault(k, {})
            if is_latest:
                todo_diffs[k].update(diffs)
    return todo_diffs, todo_projects


def receipt_ok(verdict: dict) -> bool:
    """The finalize receipt's `ok` = the SAME verdict the PR status carries
    (`contract_status.contracts_ok` over the captured enforce result, audit
    catches and gate divergence). 2026-09-06 audit (finalize-registry): the
    receipt used `ok=(not dto_mismatches)` — a ghost endpoint / never-built
    producer / diverged gate with zero DTO mismatches was recorded ok=True
    while the PR check was RED, so the admin receipt contradicted GitHub."""
    try:
        from v2.contracts.contract_status import contracts_ok  # noqa: PLC0415
        v = verdict if isinstance(verdict, dict) else {}
        return contracts_ok(v.get("enforce_result"), list(v.get("audit_catches") or []),
                            bool(v.get("finalize_diverged")))
    except Exception as e:  # noqa: BLE001
        _log.warning("receipt_ok_failed", error=str(e)[:200])
        return False


def verifier_failures_as_catches(result, contracts: list) -> list:
    """Finalize-verifier failures in the audit-catch shape, so the status
    description, `contracts_ok`, the honest-state gate and the customer note
    read ONE verdict. Non-advisory failed verdicts only."""
    out: list = []
    try:
        by_id = {str(c.get("id")): c for c in (contracts or []) if isinstance(c, dict)}
        seen: set = set()
        for v in (getattr(result, "verdicts", None) or []):
            if not isinstance(v, dict) or v.get("passed") or v.get("advisory"):
                continue
            cid = str(v.get("contract_id") or "")
            # ONE taxonomy (v2/contracts/checker.REASON_OF_CHECK): a failed atlas
            # lookup is producer_unverifiable (can't see), never "not built"; the
            # P2 checks keep their own precise reason (envelope_mismatch, ...).
            from v2.contracts.checker import reason_of_check  # noqa: PLC0415
            reason = reason_of_check(str(v.get("check") or ""))
            if not reason:
                continue
            if (cid, reason) in seen:
                continue
            seen.add((cid, reason))
            ep = ((by_id.get(cid) or {}).get("endpoint") or {})
            out.append({"reason": reason, "contract_id": cid,
                        "endpoint": ((ep.get("method") or ""), (ep.get("path") or "")),
                        "source": "finalize_gate", "detail": str(v.get("detail") or "")[:300]})
    except Exception as e:  # noqa: BLE001
        _log.warning("verifier_failures_as_catches_failed", error=str(e)[:200])
    return out


_UNBUILT_CATCH_REASONS = ("no_producer_impl", "no_registered_producer")


def registerable_contracts(ct_result, contracts: list, catches=None) -> list:
    """Only VERIFIED contracts ground later specs: checked by the finalize
    gate, not unresolved, with NO non-advisory failing verdict and NO unbuilt
    audit catch (2026-09-06 audit D3 + refutation: the verifier marks a
    contract `checked` BEFORE comparing, so a diverged / never-built promise
    was registered as locked and grounded the next spec's hallucination)."""
    verified = (set(getattr(ct_result, "contract_ids_checked", None) or [])
                - set(getattr(ct_result, "unresolved_producers", None) or []))
    failed = {str(v.get("contract_id") or "")
              for v in (getattr(ct_result, "verdicts", None) or [])
              if isinstance(v, dict) and not v.get("passed") and not v.get("advisory")}
    unbuilt = {str(c.get("contract_id") or "")
               for c in (catches or []) if isinstance(c, dict) and c.get("reason") in _UNBUILT_CATCH_REASONS}
    return [c for c in (contracts or []) if isinstance(c, dict)
            and c.get("id") in verified and str(c.get("id")) not in failed | unbuilt]


def register_verified_contracts(*, spec_id: str, tenant_id: str, workspace_id: str,
                                ct_result, contracts: list, catches: list) -> int:
    """Write the VERIFIED contracts into the cross-spec registry — called AFTER
    the consumer/producer audits and STEP C so an unbuilt catch or a failing
    verdict keeps a ghost out of the tenant's contract memory (2026-09-06
    refutation: the write used to run before the audits). Best-effort; never
    raises (I1). Returns the number of rows written."""
    if not spec_id:
        return 0
    try:
        from v2.contracts.contract_registry import register_spec_contracts  # noqa: PLC0415
        rows = registerable_contracts(ct_result, contracts, catches)
        n = register_spec_contracts(spec_id=spec_id, tenant_id=tenant_id,
                                    workspace_id=workspace_id, contracts=rows)
        if n:
            _log.info("contract_registry_recorded", spec_id=spec_id[:14], n=n,
                      contract_ids=[c.get("id") for c in rows][:10])
        return int(n or 0)
    except Exception as e:  # noqa: BLE001
        _log.warning("contract_registry_write_failed", spec_id=spec_id[:14], error=str(e)[:200])
        return 0


def reverify_after_repair(ct_result, enforce_result, contracts: list, todo_diffs: dict,
                          todo_projects: dict, *, tenant_id: str, workspace_id: str,
                          spec_id: str, catches: list, verify, lookup=None):
    """When STEP C REPAIRED a party and resolved, re-run the finalize gate and
    the consumer/producer audit on the REPAIRED diffs and return
    (ct_result, catches, todo_diffs) to judge the spec by — a repaired spec
    must not stay RED on the stale pre-repair divergence (2026-09-06
    refutation: `_ct_result` was computed before the enforce and never
    refreshed, so the head carried the conforming repair commit under
    'Contract violated: finalize_divergence'). Unchanged inputs are returned
    when nothing was repaired or the re-verify fails (fail closed on the
    original verdict)."""
    er = enforce_result if isinstance(enforce_result, dict) else {}
    diffs = er.get("diffs")
    if not (er.get("repaired") and er.get("resolved") and isinstance(diffs, dict) and diffs):
        return ct_result, catches, todo_diffs
    try:
        from v2.contracts.contract_registry import run_finalize_consumer_audit  # noqa: PLC0415
        new_result = verify(contracts=contracts, todo_diffs=diffs, todo_projects=todo_projects,
                            tenant_id=tenant_id, producer_routes_lookup=lookup)
        audit = run_finalize_consumer_audit(
            tenant_id=tenant_id, workspace_id=workspace_id, contracts=contracts,
            todo_diffs=diffs, todo_projects=todo_projects, spec_id=spec_id)
        new_catches = list(audit.get("catches") or [])
        _log.info("finalize_reverified_after_repair", spec_id=(spec_id or "?")[:14],
                  repaired=list(er.get("repaired") or [])[:6],
                  ok_before=bool(getattr(ct_result, "ok", True)), ok_after=bool(new_result.ok),
                  catches_before=len(catches or []), catches_after=len(new_catches))
        return new_result, new_catches, diffs
    except Exception as e:  # noqa: BLE001
        _log.warning("finalize_reverify_after_repair_failed", spec_id=(spec_id or "?")[:14],
                     error=str(e)[:200])
        return ct_result, catches, todo_diffs


def service_catalog(all_projects, todo_projects) -> list:
    """Every project the spec can see (tenant's + this spec's) as
    service-binding candidates for contract-service-bind. Never raises."""
    out: dict = {}
    try:
        for pid, p in (all_projects or {}).items():
            if isinstance(p, dict):
                out.setdefault(p.get("id") or pid, {**p, "id": p.get("id") or pid})
        for p in (todo_projects or {}).values():
            if isinstance(p, dict) and p.get("id"):
                out.setdefault(p["id"], p)
    except Exception as e:  # noqa: BLE001
        _log.warning("service_catalog_failed", error=str(e)[:160])
    return list(out.values())


def persist_relocks(spec_id: str, ct_result, contracts: list, session=None) -> int:
    """Persist explicitly relocked contracts and record EVERY relock event
    (applied or proposed) as a visible `contract_relock` pipeline event with
    its reason — the replacement for the old silent self-heal persist.
    Returns the number of events recorded. Best-effort; never raises (I1)."""
    relocks = list(getattr(ct_result, "relocks", None) or [])
    if not spec_id or not (relocks or getattr(ct_result, "reconciled", None)):
        return 0
    try:
        # A PROPOSED relock (stale contract) never rewrites the stored contract.
        if not relocks or any(r.get("status") == "applied" for r in relocks):
            from v2.spec import update_spec  # noqa: PLC0415
            update_spec(spec_id, contracts=contracts)
        from observability import pipeline_events as _pe  # noqa: PLC0415
        tenant = (session.get("tenant_id") or "") if isinstance(session, dict) else ""
        sid = session.get("id") if isinstance(session, dict) else None
        for ev in relocks:
            _pe.record_contract(stage="relock", spec_id=spec_id, tenant_id=tenant, session_id=sid,
                                ok=ev.get("status") == "applied", detail=ev)
        _log.info("contract_relock_events", spec_id=spec_id[:14], n=len(relocks),
                  events=[f"{r.get('contract_id')}:{r.get('status')}:{r.get('reason')}" for r in relocks][:6])
        return len(relocks)
    except Exception as e:  # noqa: BLE001
        _log.warning("contract_relock_persist_failed", spec_id=(spec_id or "?")[:14], error=str(e)[:200])
        return 0


def has_http_contracts(contracts) -> bool:
    """Whether the spec carries at least one HTTP-typed contract — the
    finalize enforce path runs on these; every other spec (none, or only
    derived `shared_dto` rows the verifier skips) takes the zero-contract
    route pass (2026-09-06 refutation)."""
    try:
        from v2.contracts.schema import http_contracts  # noqa: PLC0415
        return bool(http_contracts(contracts))
    except Exception as e:  # noqa: BLE001
        _log.warning("has_http_contracts_failed", error=str(e)[:120])
        return bool(contracts)


def capture_verdict(box: dict, ct_result, contracts: list, enforce_result, catches: list) -> list:
    """Merge the finalize-gate failures into the audit catches and keep the
    whole verdict in `box` for the later re-post on the PR head. Returns the
    merged catches."""
    from v2.contracts.checker import normalize  # noqa: PLC0415
    merged = normalize(list(catches or []) + verifier_failures_as_catches(ct_result, contracts),
                       enforce_result)
    box.update({
        "enforce_result": enforce_result, "audit_catches": merged,
        "finalize_diverged": (not getattr(ct_result, "ok", True)),
        "finalize_reason": ("" if getattr(ct_result, "ok", True)
                            else (getattr(ct_result, "error_message", "") or "")),
    })
    return merged


async def publish_pending_early(milestones_per_project, all_projects, spec_id: str,
                                resolve_repo_full_and_token, log) -> None:
    """Post `pending` on every delivered commit BEFORE the contract gate runs
    (a crash below must leave the PR "waiting for status", never status-less;
    2026-09-06 audit D7). Best-effort; never raises."""
    try:
        from v2.contracts.contract_status import (  # noqa: PLC0415
            build_pr_targets,
            publish_pending_statuses,
        )

        async def _rt(pid):
            return await resolve_repo_full_and_token((all_projects or {}).get(pid) or {}, pid)
        await publish_pending_statuses(
            pr_targets=build_pr_targets(milestones_per_project), resolve_repo_token=_rt,
            log=lambda m: log().info("contract-status %s: %s", (spec_id or "?")[:14], m))
    except Exception as e:  # noqa: BLE001
        _log.warning("contract_status_early_pending_failed", spec_id=(spec_id or "?")[:14],
                     error=str(e)[:200])


async def repost_contract_status_on_head(
    *, project_id: str, project: dict, branch: str, pr_url: str, spec_id: str,
    verdict: dict, session, resolve_repo_full_and_token, log, fallback_sha: str = "",
) -> None:
    """Re-post the finalize verdict on the sha that is the PR head NOW (a
    repair/self-heal commit moved it since the early post → GitHub showed
    "waiting for status" and the 90-min backfill painted a generic failure;
    2026-09-06 audit D2)."""
    try:
        from v2 import workspace_pool as _wp  # noqa: PLC0415
        sha = ""
        try:
            sid = ""
            if isinstance(session, dict):
                sid = str(((session.get("data") or {}).get("spec_id")) or spec_id or "")
            if sid:
                sha = _wp.head_sha(_wp.workspace_path(sid, project_id)) or ""
        except Exception as e:  # noqa: BLE001
            _log.debug("repost_head_sha_failed", error=str(e)[:120])
        sha = (sha or fallback_sha or "").strip()
        if not sha:
            return
        from v2.contracts.contract_status import (  # noqa: PLC0415
            publish_spec_contract_statuses,
        )

        async def _rt(pid):
            return await resolve_repo_full_and_token(project or {}, pid)
        await publish_spec_contract_statuses(
            pr_targets=[{"project_id": project_id, "sha": sha, "target_url": pr_url}],
            enforce_result=verdict.get("enforce_result"),
            audit_catches=verdict.get("audit_catches") or [],
            resolve_repo_token=_rt,
            finalize_diverged=bool(verdict.get("finalize_diverged")),
            finalize_reason=str(verdict.get("finalize_reason") or ""), spec_id=spec_id,
            log=lambda m: log().info("contract-status %s: %s", (spec_id or "?")[:14], m),
        )
        _log.info("contract_status_reposted_on_head", project=project_id[:14],
                  sha=sha[:10], branch=branch)
        # the RED check's full "what differs / where /
        # what to do" as ONE PR comment (updated in place on a re-run).
        from v2.contracts import drift_explain as _dx  # noqa: PLC0415
        await _dx.comment_on_pr(verdict=verdict, project_id=project_id, pr_url=pr_url,
                                spec_id=spec_id, resolve_repo_token=_rt)
    except Exception as e:  # noqa: BLE001
        _log.warning("contract_status_repost_failed", project=project_id[:14], error=str(e)[:200])


async def after_pr_open(
    *, project_id: str, project: dict, branch: str, pr_url: str, spec_id: str,
    verdict: dict, session, resolve_repo_full_and_token, log, fallback_sha: str = "",
) -> None:
    """Right after finalize opened (or found) a project's PR: the PR-ready notice
    first, then the finalize
    verdict re-posted on the PR head — this is the ONE
    route check of the step (2026-11-02). Never raises."""
    try:
        from v2.orchestration import pr_ready_early as _pre  # noqa: PLC0415
        await _pre.on_pr_opened(session=session, spec_id=spec_id, project_id=project_id,
                                project=project, pr_url=pr_url)
    except Exception as e:  # noqa: BLE001
        _log.warning("pr_ready_early_failed", project=(project_id or "")[:14], error=str(e)[:200])
    if verdict:
        await repost_contract_status_on_head(
            project_id=project_id, project=project, branch=branch, pr_url=pr_url, spec_id=spec_id,
            verdict=verdict, session=session, resolve_repo_full_and_token=resolve_repo_full_and_token,
            log=log, fallback_sha=fallback_sha)


def atlas_producer_routes_lookup(tenant_id: str):
    """`producer_routes_lookup` for the finalize verifier: the FRESH routes a
    producer project already serves (atlas `producer_routes_for`). Returns []
    when the atlas has nothing (the verifier fails closed); None only when the
    atlas call itself fails (distinct `producer_routes_unavailable` verdict)."""
    def _lookup(project: dict):
        if not isinstance(project, dict) or not project.get("id"):
            return []
        try:
            import time  # noqa: PLC0415

            from atlas.db import producer_routes_for  # noqa: PLC0415
            from v2.contracts import atlas_trust as _at  # noqa: PLC0415
            from v2.contracts.route_existence import route_fresh  # noqa: PLC0415
            now = time.time()
            rows = list(_at.read_routes(producer_routes_for, tenant_id,
                                        workspace_id=project.get("workspace_id") or "",
                                        project_id=project.get("id") or "") or [])   # was LIMIT 500 (spec_e9dbb034)
            fresh = [r for r in rows if route_fresh(r, now_ts=now)]
            # Evidence of PRESENCE is never discarded. The 72h TTL guards
            # evidence of ABSENCE, which an EMPTY `rows` already expresses.
            # `fresh or rows` looked equivalent but was not: as soon as ONE
            # sibling route happened to be re-indexed, every 72h-old row was
            # dropped — including the row proving THIS contract's route is
            # served — and a correct no-diff producer flipped to "promised but
            # never built" (2026-09-07 hunt). Partial staleness is the normal
            # state of an atlas, so this fired on ordinary projects.
            use = rows
            return _at.mark([{"method": (r.get("method") or ""), "path": (r.get("path") or ""),
                              "stale": r not in fresh} for r in use])
        except Exception as e:  # noqa: BLE001
            _log.warning("finalize_producer_routes_lookup_failed",
                         project=(project.get("id") or "")[:14], error=str(e)[:200])
            return None
    return _lookup


def tenant_projects_for_route_pool(all_projects: dict, tenant_id: str) -> list:
    """Every project of THIS tenant (the projects table is cross-tenant; a
    route pool must never reach across a tenant boundary)."""
    if not tenant_id:
        return []
    return [p for p in (all_projects or {}).values()
            if isinstance(p, dict) and p.get("tenant_id") == tenant_id]


def unserved_routes(catches: list) -> list[str]:
    """`route_not_served` endpoints as "METHOD /path" labels (the catch's
    `endpoint` is a string or a (method, path) pair)."""
    out: list[str] = []
    for c in (catches or []):
        if not isinstance(c, dict) or c.get("reason") != "route_not_served":
            continue
        ep = c.get("endpoint")
        if isinstance(ep, (list, tuple)):
            ep = " ".join(str(x) for x in ep if x)
        ep = str(ep or "").strip()
        if ep and ep not in out:
            out.append(ep)
    return out


def spec_contracts_were_waived(spec_id: str, session) -> bool:
    """Did this spec ship with ZERO contracts because the spec-gen degrade
    WAIVED the `multi_project_requires_contracts` validator gate? Read from
    the durable marker (`specs.analysis.contracts_inferred`, written by
    `persist_ids.analysis_extras`) with the in-flight session as fallback.
    True means the finalize route-existence pass is the only enforcement this
    spec will get, so it must run regardless of the rollout flag's default.
    Never raises."""
    try:
        from v2.contracts.persist_ids import FORCED_SERIAL  # noqa: PLC0415
        if spec_id:
            from v2.spec import get_spec  # noqa: PLC0415
            row = get_spec(spec_id) or {}
            analysis = row.get("analysis")
            if isinstance(analysis, str):
                import json  # noqa: PLC0415
                try:
                    analysis = json.loads(analysis)
                except (ValueError, TypeError) as je:
                    _log.warning("finalize_degraded_marker_unparseable",
                                 spec_id=(spec_id or "?")[:14], error=str(je)[:120])
                    analysis = None
            if isinstance(analysis, dict) and str(
                    analysis.get("contracts_inferred") or "").strip() == FORCED_SERIAL:
                return True
        data = session.get("data") if isinstance(session, dict) else None
        data = data if isinstance(data, dict) else {}
        for holder in (data.get("spec"), data.get("parsed_spec"), data):
            if isinstance(holder, dict) and holder.get("contracts_degraded"):
                return True
    except Exception as e:  # noqa: BLE001
        _log.warning("finalize_degraded_marker_read_failed",
                     spec_id=(spec_id or "?")[:14], error=str(e)[:120])
    return False


async def zero_contract_route_pass(**kw) -> dict | None:
    """the zero-contract route pass runs after the PRs are open — bounded (None on timeout)."""
    from v2.orchestration import final_no_wait as _fnw  # noqa: PLC0415
    return await _fnw.bounded("zero_contract", _zero_contract_route_pass(**kw), spec_id=str(kw.get("spec_id") or ""),
                              tenant_id=str((kw.get("session") or {}).get("tenant_id") or ""))


async def _zero_contract_route_pass(
    *, session, milestones_per_project, all_projects, spec_id: str, publish,
    notify=None, completed_todos=None, verdict_box=None,
    resolve_repo_full_and_token=None, log=None, degraded: bool = False,
) -> dict:
    """Finalize pass for a spec with NO contracts (single-project specs —
    spec_5bc72e4836e was literally "the frontend paths don't match the
    backend" and ran with zero contracts and no registry check): run the
    contract-independent route-existence check with the producer pool widened
    to the tenant's projects, and `publish` (the pipeline's contract-status
    poster) RED when a consumer call resolves to a route nobody serves at that
    path. When it fires, `notify(text)` (the pipeline's customer send) ALSO
    tells the customer ONE bilingual line naming the unserved route(s) —
    before, the RED was painted on GitHub only and the customer read
    "completed" (2026-09-06 audit, finalize-registry). Returns the check
    result. Best-effort; never raises.

    2026-09-06 refutation: when the check RAN it always publishes — GREEN
    with no catches (before, a clean single-project PR got no status and the
    90-min backfill painted it `failure`), `pending` first, and the verdict is
    written into `verdict_box` so `_finalize_one_project` re-posts it on the
    sha that is the PR head (a preflight self-heal commit can move it). A
    skipped check (flag off / error) publishes nothing — never a GREEN that
    claims a verification that did not run, never a dangling pending."""
    try:
        from v2.contracts.contract_registry import (  # noqa: PLC0415
            run_zero_contract_route_check,
        )
        tenant = (session.get("tenant_id") or "") if isinstance(session, dict) else ""
        diffs, projs = collect_finalize_todo_diffs(
            milestones_per_project, all_projects, completed_todos)
        if not any(diffs.values()):
            return {"skipped": "no_diffs", "catches": []}
        res = run_zero_contract_route_check(
            tenant_id=tenant, todo_diffs=diffs, todo_projects=projs, spec_id=spec_id,
            tenant_projects=tenant_projects_for_route_pool(all_projects, tenant),
            force=bool(degraded),
        ) or {}
        catches = list(res.get("catches") or [])
        ran = not res.get("skipped")
        res = dict(res)
        _log.info("finalize_zero_contract_route_check",
                  spec_id=(spec_id or "?")[:14], pooled=res.get("pooled", 0),
                  mismatch=len(catches), skipped=res.get("skipped", ""),
                  degraded=bool(degraded), consumer_calls=res.get("consumer_calls", 0))
        # A spec with NO http contract that publishes NOTHING is not neutral:
        # `compliance_seed.should_backfill_squad` paints the Squad PR `failure`
        # 90 minutes later (fail-closed doctrine), so correct single-project
        # work collects a RED "contract compliance" for no reason but a rollout
        # flag being off. Scope is the honest verdict there: nothing cross-repo
        # governs this PR. A spec whose contracts were WAIVED is the exception —
        # cross-repo work DID happen unverified, so it keeps the fail-closed
        # RED (2026-09-06 live: 7 statuses posted in 14 days across ~20 specs).
        if not (ran or catches) and not degraded:
            _log.info("finalize_zero_contract_scope_green",
                      spec_id=(spec_id or "?")[:14], skipped=res.get("skipped", ""))
            ran = True
        if ran or catches:
            if resolve_repo_full_and_token is not None and log is not None:
                await publish_pending_early(milestones_per_project, all_projects, spec_id,
                                            resolve_repo_full_and_token, log)
            verdict = {"enforce_result": None, "audit_catches": catches,
                       "finalize_diverged": False, "finalize_reason": ""}
            if isinstance(verdict_box, dict):
                verdict_box.update(verdict)
            await publish(
                milestones_per_project=milestones_per_project,
                all_projects=all_projects, enforce_result=None,
                audit_catches=catches, spec_id=spec_id,
                finalize_diverged=False, session=session,
            )
            res["published"] = "red" if catches else "green"
        if catches:
            routes = unserved_routes(catches)
            if notify is not None and routes:
                try:
                    from v2.contracts.finalize_gate import (  # noqa: PLC0415
                        unserved_route_customer_message,
                    )
                    await notify(unserved_route_customer_message(routes))
                    res["notified"] = routes
                except Exception as e:  # noqa: BLE001
                    _log.warning("finalize_zero_contract_notify_failed",
                                 spec_id=(spec_id or "?")[:14], error=str(e)[:200])
        return res
    except Exception as e:  # noqa: BLE001
        _log.warning("finalize_zero_contract_route_check_crashed",
                     spec_id=(spec_id or "?")[:14], error=str(e)[:200])
        return {"skipped": "error", "catches": []}
