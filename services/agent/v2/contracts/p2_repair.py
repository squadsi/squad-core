"""F4 + F5 (2026-11-09): proven finalize-gate findings are REPAIRED on the same PR, unproven rows re-checked at PR head.

S-AKXQ8J: the finalize gate proved wrong_service for POST /v1/funnel-ai/guide-step (the Main App called it on
environment.API = Backend V1; only the AI service serves it). STEP C (contract_registry.run_finalize_enforce_repair)
re-runs only route-treaty rows, so the proven P2 finding never reached it: attempts 0, repaired 0 - in 14 days no
proven mismatch was auto-repaired. And problem #1 (an unverifiable/no_facts row) went to the card without a
re-check of the PR head, where the call existed.

F4 contract-repair-p2 (default on)
    rows(...)      the finalize gate's PROVEN P2 verdicts that name the party to fix (wrong_service,
                   request_body_mismatch -> the consumer; a field_drift / envelope row that carries its own side +
                   party_key -> that party) as STEP-C drift rows with a binding directive (the target service and
                   base-URL key for wrong_service, v2/contracts/target_service.py).
    rechecker(...) the callable STEP C uses: initial rows from the finalize result, and after each repair pass a
                   FRESH finalize verify on the repaired diffs + re-read full files. A row clears only when that
                   re-check no longer proves it (fail-closed). Same loop, same 2-attempt budget, same PR branch.
F5 contract-pr-head-recheck (default on)
    recheck_unproven(...) re-runs the route-treaty verify on the PR-level diffs (every party of the same project
                   merged - what the PR head contains) for the rows that are still UNKNOWN; a row that the PR head
                   satisfies is dropped. Only rows still unresolved reach the card.

Pure given its callables; never raises (a failure keeps the input unchanged = today's behaviour).
"""
from __future__ import annotations

import os
from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.contracts.p2_repair")
SOURCE = "finalize_gate_p2"
CONSUMER_CHECKS = ("wrong_service", "request_body_mismatch")
SIDED_CHECKS = ("field_drift", "envelope_mismatch", "dto_field_drift")


def _on(flag: str, tenant_id: str = "") -> bool:
    raw = ""
    try:
        from flags import service as _flags  # noqa: PLC0415
        raw = str(_flags.get(flag, tenant_id=tenant_id or None, default="") or "")
    except Exception as e:  # noqa: BLE001 - flag store down -> env
        _log.debug("p2_repair_flag_failed", flag=flag, error=str(e)[:120])
    return (raw or os.getenv(flag, "on") or "on").strip().lower() not in ("off", "0", "false", "no", "shadow")


def _contract(contracts: list, cid: str) -> dict:
    return next((c for c in contracts or [] if isinstance(c, dict) and str(c.get("id") or "") == cid), {})


def _lookup(key: str, mapping: dict):
    if not key or not isinstance(mapping, dict):
        return None
    if key in mapping:
        return mapping[key]
    if key.startswith("idx:"):
        try:
            return mapping.get(int(key[4:]))
        except ValueError as e:
            _log.debug("p2_repair_party_key_unparsable", key=key[:24], error=str(e)[:60])
            return None
    return None


def directive(v: dict, contract: dict, target: Optional[dict] = None) -> str:
    """The binding re-run directive for one proven finding (English, executor-facing)."""
    ep = (contract or {}).get("endpoint") or {}
    route = f"{str(ep.get('method') or '').upper()} {ep.get('path') or ''}".strip()
    check = str(v.get("check") or "")
    detail = str(v.get("detail") or "")[:400]
    head = f"## CRITICAL - CONTRACT_{check.upper()} on contract {v.get('contract_id')} (proven at finalize)\n"
    if check == "wrong_service":
        t = target or {}
        if t.get("expr"):
            where = f"base-URL key {t['expr']}" + (f" (= {t['host']})" if t.get("host") else "")
        else:
            where = f"the base URL that points at {t.get('producer_name') or 'the producer service'}"
        return (head + f"This consumer calls {route} on the wrong service: {detail}\n"
                f"Change ONLY the base URL of this call so it goes to {t.get('producer_name') or 'the producer'}: "
                f"use {where}. Keep the same method, path, request body, response handling and every other change of "
                f"this step. If that base key does not exist in the environment files yet, add it next to the existing "
                f"keys (same files, same style) - do not hard-code a host in the service.")
    if check == "request_body_mismatch":
        return (head + f"The request body this consumer sends for {route} does not match what the producer reads: "
                f"{detail}\nSend EXACTLY the contract's request fields (names and casing). Change nothing else.")
    return (head + f"{route}: {detail}\nMake this side's wire field names EXACTLY the contract's (names and casing; "
            f"for C# / ASP.NET mind the serializer's camelCase default - use JsonPropertyName or the contract "
            f"names). Change nothing else.")


def rows(result: Any, contracts: list, todo_projects: dict, *, target_for: Optional[Callable] = None) -> list:
    """STEP-C drift rows for the proven, party-attributable finalize-gate verdicts of result."""
    out: list = []
    try:
        from v2.contracts import verdict as v3  # noqa: PLC0415
        from v2.contracts.checker import reason_of_check  # noqa: PLC0415
        seen: set = set()
        for v in list(getattr(result, "verdicts", None) or []):
            if not isinstance(v, dict) or v.get("passed") or v.get("advisory"):
                continue
            check = str(v.get("check") or "")
            reason = reason_of_check(check) or check
            side = str(v.get("side") or ("consumer" if check in CONSUMER_CHECKS else ""))
            party = str(v.get("party_key") or "")
            if reason not in v3.DRIFT_REASONS or reason == "stale_contract" or not side or not party:
                continue
            if check not in CONSUMER_CHECKS + SIDED_CHECKS:
                continue
            key = (party, str(v.get("contract_id") or ""), check)
            if key in seen:
                continue
            seen.add(key)
            c = _contract(contracts, key[1])
            tgt = None
            if target_for is not None and check == "wrong_service":
                tgt = target_for(c, _lookup(party, todo_projects))
            out.append({"contract_id": key[1], "side": side, "party_key": party, "reason": reason, "check": check,
                        "source": SOURCE, "proven": True, "emitted_endpoint": None,
                        "evidence": dict(v.get("evidence") or {}), "detail": str(v.get("detail") or "")[:400],
                        "directive": directive(v, c, tgt)})
    except Exception as e:  # noqa: BLE001
        _log.warning("p2_repair_rows_failed", error=str(e)[:160])
    return out


def _tag(r: dict) -> str:
    return str(r.get("contract_id")) + ":" + str(r.get("check")) + ":" + str(r.get("party_key"))[:16]


def rechecker(first: Any, verify: Callable, *, contracts: list, todo_projects: dict, tenant_id: str = "",
              full_files_for: Optional[Callable] = None, target_for: Optional[Callable] = None,
              **verify_kwargs) -> Optional[Callable]:
    """fn(diffs, initial_pass) -> drift rows for STEP C, or None when contract-repair-p2 is off."""
    initial = rows(first, contracts, todo_projects, target_for=target_for)

    def recheck(diffs: dict, initial_pass: bool = False) -> list:
        if initial_pass:
            return list(initial)
        try:
            ff = full_files_for(diffs) if full_files_for else verify_kwargs.get("party_full_files")
            kw = dict(verify_kwargs)
            kw["party_full_files"] = ff or None
            res = verify(contracts=contracts, todo_diffs=diffs, todo_projects=todo_projects, tenant_id=tenant_id, **kw)
            return rows(res, contracts, todo_projects, target_for=target_for)
        except Exception as e:  # noqa: BLE001 - fail closed: the rows stay proven
            _log.warning("p2_repair_recheck_failed", error=str(e)[:160])
            return list(initial)
    if initial:
        _log.info("contract_p2_repair_rows", n=len(initial), rows=[_tag(r) for r in initial][:6])
    return recheck


def split_residual(drift: list) -> tuple:
    """(route rows, P2 rows) - the P2 rows are already on the card via the finalize-gate catches."""
    route = [d for d in drift or [] if not (isinstance(d, dict) and d.get("source") == SOURCE)]
    return route, [d for d in drift or [] if isinstance(d, dict) and d.get("source") == SOURCE]


def pr_level_diffs(todo_diffs: dict, todo_projects: dict) -> dict:
    """Every party's diff replaced by the union of the diffs of all parties of the SAME project (= the PR head:
    one branch / PR per project), keyed exactly like the input."""
    by_pid: dict = {}
    for k, d in (todo_diffs or {}).items():
        p = (todo_projects or {}).get(k)
        pid = p.get("id") if isinstance(p, dict) else None
        if pid and isinstance(d, dict):
            merged = by_pid.setdefault(pid, {})
            for path, txt in d.items():
                merged.setdefault(path, txt)
    out: dict = {}
    for k, d in (todo_diffs or {}).items():
        p = (todo_projects or {}).get(k)
        pid = p.get("id") if isinstance(p, dict) else None
        out[k] = dict(by_pid.get(pid) or d or {}) if pid else d
    return out


def recheck_unproven(enforce_result: Optional[dict], verify: Optional[Callable], *, contracts: list, todo_diffs: dict,
                     todo_projects: dict, tenant_id: str = "", **verify_kwargs) -> Optional[dict]:
    """F5: drop UNKNOWN residual rows the PR head satisfies. Returns the (possibly) updated enforce result."""
    er = enforce_result if isinstance(enforce_result, dict) else None
    try:
        if er is None:
            return er
        from v2.contracts import verdict as v3  # noqa: PLC0415
        residual = [r for r in (er.get("residual") or []) if isinstance(r, dict)]
        unknown = [r for r in residual if r.get("unverifiable") or str(r.get("reason") or "") not in v3.DRIFT_REASONS]
        if not unknown:
            return er
        if verify is None:
            from v2.contracts.contract_registry import verify_endpoints_against_treaty as verify  # noqa: PLC0415
        res = verify(tenant_id=tenant_id, contracts=contracts, todo_diffs=pr_level_diffs(todo_diffs, todo_projects),
                     todo_projects=todo_projects, **verify_kwargs)
        still = {(d.get("contract_id"), d.get("party_key"), d.get("reason")) for d in (res.get("drift") or [])
                 if isinstance(d, dict)}
        cleared = [r for r in unknown if (r.get("contract_id"), r.get("party_key"), r.get("reason")) not in still]
        if not cleared:
            return er
        keep = [r for r in residual if r not in cleared]
        out = dict(er)
        out["residual"] = keep
        out["pr_head_cleared"] = [str(r.get("contract_id")) + ":" + str(r.get("party_key")) for r in cleared]
        if not keep:
            out.update(resolved=True, honest_note="")
        _log.info("contract_pr_head_recheck", cleared=len(cleared), left=len(keep), rows=out["pr_head_cleared"][:6])
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("contract_pr_head_recheck_failed", error=str(e)[:160])
        return er


def step_c_rechecker(ct_result: Any, verify: Optional[Callable] = None, *, session: Optional[dict] = None,
                     spec_id: str = "", contracts: Optional[list] = None, todo_projects: Optional[dict] = None,
                     all_projects: Optional[dict] = None, full_files_for: Optional[Callable] = None):
    """The STEP-C p2 callable for spec_pipeline_v2: the same finalize verify the gate ran (same lookups / catalog),
    re-run on the repaired diffs with freshly read full files. None when off or when there is nothing proven."""
    try:
        if ct_result is None:
            return None
        from v2.orchestration import finalize_contracts as _fc  # noqa: PLC0415
        if verify is None:
            from v2.contracts.verifier import verify_spec_finalize as verify  # noqa: PLC0415
        tenant = str((session or {}).get("tenant_id") or "") if isinstance(session, dict) else ""
        catalog = _fc.service_catalog(all_projects, todo_projects)
        from v2.contracts import target_service as _ts  # noqa: PLC0415

        def _target(contract: dict, consumer: Optional[dict]) -> dict:
            pid = str((consumer or {}).get("id") or "") if isinstance(consumer, dict) else ""
            return _ts.resolve(contract, consumer, catalog, _ts.base_texts(_ts.roots_for_project(pid, spec_id)))
        return rechecker(ct_result, verify, contracts=list(contracts or []), todo_projects=todo_projects or {},
                         tenant_id=tenant, full_files_for=full_files_for, target_for=_target,
                         producer_routes_lookup=_fc.atlas_producer_routes_lookup(tenant), service_catalog=catalog)
    except Exception as e:  # noqa: BLE001
        _log.warning("p2_repair_step_c_failed", error=str(e)[:160])
        return None


__all__ = ["CONSUMER_CHECKS", "SOURCE", "directive", "pr_level_diffs", "recheck_unproven",
           "rechecker", "rows", "split_residual", "step_c_rechecker"]
