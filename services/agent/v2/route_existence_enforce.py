"""v2/route_existence_enforce.py — ENFORCE the consumer→producer route-existence
check for specs that DO carry an http contract.

Ground truth (2026-09-15, verified against live prod flags + 21d of shadow logs):
the route-existence engine is fully built and ON in prod (`route_existence=true`),
but for a spec that carries an http contract it runs SHADOW / log-only
(`_route_existence_shadow`, contract_registry.py:651 — "non-blocking (I1)"). A
consumer HTTP call that is NOT governed by that contract — e.g. spec_0679d9ffd's
bulk-certificate `POST /api/courses/grantcertificatelist`, spec_b1ea9dae5's B2B
sub-library CRUD — is then only LOGGED (`would_fire`) and the broken feature
ships `partial_success`. The zero-contract path (`zero_contract_route_pass`)
already RED-holds + notifies for specs WITHOUT an http contract; this closes the
same hole for specs WITH one.

This module is the thin ENFORCE decision + the residual-catch collector. It does
NOT re-implement the check (that is `contract_registry.route_existence_check`) and
does NOT publish (the finalize compliance status already posts RED on a
`route_not_served` catch — `finalize_gate._UNBUILT_REASONS`). It only decides
whether to enforce (flag) and returns the `route_not_served` catches for the
caller to MERGE into the single finalize compliance-status verdict.

Master flag `route_existence` (detection; already on in prod) AND
`route_existence_enforce` (default OFF) must BOTH be on to enforce — so shadow
detection keeps running fleet-wide while enforce is founder-tenant-first. The
kill-switch survives (`route_existence_enforce=off` always wins). Never raises;
returns [] / "off" on any error (I1: never break finalize).
"""
from __future__ import annotations

from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.route_existence_enforce")


def _flag_on(name: str, tenant_id: str, default: bool) -> bool:
    try:
        from flags import is_on  # noqa: PLC0415
        return is_on(name, tenant_id=tenant_id or None, default=default)
    except Exception as e:  # noqa: BLE001
        _log.warning("route_existence_enforce_flag_read_failed", flag=name, error=str(e))
        return default


def mode(tenant_id: str = "") -> str:
    """'off' | 'shadow' | 'apply'. `apply` merges `route_not_served` catches into
    the finalize compliance verdict (RED-holds the PR). `shadow` is a no-op at the
    finalize seam (the measurement lives in `_route_existence_shadow`).

    is a HARD operator override (parity
    with the other probes' env switches): `off`/`false`/`0`/`no` → off; `shadow`
    → shadow; `on`/`true`/`1`/`yes`/`apply` → apply. An unrecognized value is
    ignored (logged) and falls through to the flags. With NO env set, requires the
    MASTER `route_existence` flag on first (enforce is meaningless without
    detection), then reads `route_existence_enforce`. Never raises."""
    # Master `route_existence` defaults ON (owner rule 2026-11-09, flagship2; a
    # row = false is the rollback). `route_existence_enforce` deliberately stays
    # default OFF (per-tenant opt-in; Example has it): the 7-day replay found a
    # live false positive on Acme (spec_464cbc589, GET /v1/funnels/{id}/structure
    # — the producer's controller prefix sat outside the diff hunk), which ENFORCE
    # would have redone and RED-held on a correct PR.
    if not _flag_on("route_existence", tenant_id, default=True):
        return "off"  # detection off → nothing to enforce
    # 2026-11-16 (Squad fix #4): the spec_464cbc589 false positive is fixed (a diff route
    # with a leading param now pools as rel and suffix-folds) → enforce defaults ON for all
    # tenants (owner rule: features ship on); a route_existence_enforce=false row = rollback.
    return "apply" if _flag_on("route_existence_enforce", tenant_id, default=True) else "off"


def residual_route_catches(
    *, tenant_id: str, todo_diffs: Optional[dict], todo_projects: Optional[dict],
    extra_projects: Optional[list] = None, producer_pool: Optional[list] = None,
) -> list:
    """The `route_not_served` catches for this spec's consumer calls — the ones a
    producer serves the RESOURCE for but NOT at the called path (the 404 class),
    resolved against the pooled producer routes (this-spec delivered ∪ fresh
    atlas ∪ tenant projects). Wraps the built `route_existence_check`; `absent`
    (resource nowhere → genuinely new / external) stays SILENT. Never raises."""
    try:
        from v2.contracts.contract_registry import route_existence_check  # noqa: PLC0415
        res = route_existence_check(
            tenant_id=tenant_id, todo_diffs=todo_diffs, todo_projects=todo_projects,
            extra_projects=extra_projects, producer_pool=producer_pool) or {}
        catches = list(res.get("catches") or [])
        if catches:
            _log.warning("route_existence_enforce_residual",
                         pooled=res.get("pooled", 0), n=len(catches),
                         endpoints=[c.get("endpoint") for c in catches][:6])
        elif res.get("skipped"):
            _log.info("route_existence_enforce_skipped", reason=res.get("skipped"))
        return catches
    except Exception as e:  # noqa: BLE001
        _log.warning("route_existence_enforce_residual_failed", error=str(e))
        return []


# Forced re-dos per todo before we stop (never a zombie loop; mirrors route_coherence).
_MAX_REDOS = 1


def _todo_diffs_by_project(todo_result: dict, projects: Optional[dict]):
    """{project_id: {path: patch}} + {project_id: project_dict} for THIS todo's
    committed milestones — the per-file diffs the executor stamped. This is the
    dict shape `_cons_facts_from_diff` consumes."""
    diffs: dict = {}
    tp: dict = {}
    for m in (todo_result.get("milestones") or []):
        if not isinstance(m, dict):
            continue
        pid = m.get("project_id") or ""
        dpf = m.get("diff_per_file") or {}
        if not (pid and isinstance(dpf, dict) and dpf):
            continue
        diffs.setdefault(pid, {}).update(dpf)
        proj = (projects or {}).get(pid)
        tp[pid] = proj if isinstance(proj, dict) else {"id": pid}
    return diffs, tp


def _producer_project_dicts(spec: dict, projects: Optional[dict], todo_result: dict) -> list:
    """Every project the spec/tenant touches EXCEPT the one(s) this todo edited —
    the potential producers whose real routes we pool the consumer calls against."""
    here = {m.get("project_id") for m in (todo_result.get("milestones") or [])
            if isinstance(m, dict) and m.get("project_id")}
    allp: set = set()
    for key in ("edit_project_ids", "project_ids"):
        for pid in (spec or {}).get(key, []) or []:
            if pid:
                allp.add(pid)
    if not allp:
        # Single-project spec: fall back to the tenant's OTHER projects, but never
        # cross a tenant boundary (the projects map can be cross-tenant).
        tenants = {((projects or {}).get(p) or {}).get("tenant_id") for p in here}
        tenants.discard(None)
        tenants.discard("")
        allp = {p for p, proj in (projects or {}).items()
                if p and isinstance(proj, dict)
                and (not tenants or proj.get("tenant_id") in tenants)}
    return [((projects or {}).get(p) or {"id": p}) for p in allp if p and p not in here]


def _realign_directive(catches: list, pool: list) -> str:
    from v2.contracts.route_existence import matching_resource_routes  # noqa: PLC0415
    lines = [
        "ROUTE_NOT_SERVED — this project calls backend route(s) that NO project in "
        "this task serves at that path. The resource exists at a DIFFERENT path, so "
        "these calls will 404 at runtime:",
    ]
    pool_dicts = [{"path": p} for p in (pool or [])]
    for c in catches:
        ep = str(c.get("endpoint") or "")
        url = ep.split(" ", 1)[1] if " " in ep else ep
        real = matching_resource_routes(url, pool_dicts)
        if real:
            lines.append(f"- you call `{ep}`, but the backend serves this resource at: "
                         + ", ".join(f"`{r}`" for r in real) + ".")
        else:
            lines.append(f"- you call `{ep}`, which no backend project serves.")
    lines.append(
        "Fix the call to hit the backend's EXISTING route for this resource "
        "(correct the path/casing to what the backend actually serves). Do NOT "
        "invent a route the backend does not have. If the resource genuinely needs "
        "a NEW backend endpoint (no equivalent exists), leave the call as-is — that "
        "is out of scope for this realign.")
    return "\n".join(lines)


def redo_directive_for_todo(
    *, session: dict, spec: dict, todo: dict, todo_result: dict,
    projects: Optional[dict], attempt_no: int,
) -> Optional[str]:
    """Gate E (called from `_enforce_contracts_after_todo` alongside
    route_coherence). After a CONSUMER todo commits, if a call it made resolves to
    a route NO producer serves at that path (`route_not_served` mismatch = the
    resource exists elsewhere → the frontend guessed the path), return a bounded
    realign directive naming the producer's REAL routes (caller flips the todo to
    an internal re-do). None when off / no mismatch / budget exhausted. This is
    the REPAIR (make the projects agree), complementing the finalize RED-hold.
    Never raises (I1: block = internal re-do, never a customer error)."""
    try:
        if not todo_result.get("ok"):
            return None
        tenant = (session.get("tenant_id") or "") if isinstance(session, dict) else ""
        if mode(tenant) != "apply":
            return None
        diffs, tp = _todo_diffs_by_project(todo_result, projects)
        if not diffs:
            return None
        from v2.contracts.contract_registry import route_existence_check  # noqa: PLC0415
        res = route_existence_check(
            tenant_id=tenant, todo_diffs=diffs, todo_projects=tp,
            extra_projects=_producer_project_dicts(spec, projects, todo_result)) or {}
        catches = [c for c in (res.get("catches") or [])
                   if c.get("reason") == "route_not_served"]
        if not catches:
            return None
        _log.warning("route_existence_redo_found", attempt_no=attempt_no,
                     n=len(catches), endpoints=[c.get("endpoint") for c in catches][:6])
        if int(attempt_no or 1) > _MAX_REDOS:
            _log.warning("route_existence_redo_budget_exhausted", attempt_no=attempt_no)
            return None
        return _realign_directive(catches, res.get("pool") or [])
    except Exception as e:  # noqa: BLE001
        _log.warning("route_existence_redo_failed", error=str(e))
        return None


__all__ = ["mode", "residual_route_catches", "redo_directive_for_todo"]
