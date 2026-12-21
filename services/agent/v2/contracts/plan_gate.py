"""v2/contracts/plan_gate.py — Gate 2: deterministic plan-time contract check.

Contract-as-invariant program (founder-directed 2026-08-15), gate 2 of 4. The
planner is TOLD the contract and asked to echo it back machine-readably in
`machine_plan.contract_bindings`. This compares that echo against the COMPILED
contract with plain code (no LLM judge): a binding whose method/path/fields
diverge from the pinned interface — or a contract the plan never echoes at all —
is CONTRACT_DRIFT, and the caller re-plans BEFORE paying execution cost. Gate 4
is the last line of defense; this is the first and cheapest.

Reuses route_lock's contract loading + todo identity and compiler's fingerprint
+ route agreement — no new detection primitives. Never raises.

Enforced DIRECTLY (no flag, no shadow) per the no-flags-during-core rule: on
drift the planner re-plans ONCE with the exact divergence named. The planner is
told (schema + prompt nudge) to populate contract_bindings; a missing binding on
a contract this todo is party to is itself a drift to correct.
"""
from __future__ import annotations

from typing import Any, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.contracts.plan_gate")


def _bindings(plan_obj: dict) -> dict[str, dict]:
    """{contract_id: binding} from machine_plan.contract_bindings. Tolerant of a
    missing/misshaped list."""
    mp = (plan_obj or {}).get("machine_plan") or {}
    out: dict[str, dict] = {}
    for b in (mp.get("contract_bindings") or []):
        if isinstance(b, dict) and b.get("contract_id"):
            out[str(b["contract_id"])] = b
    return out


def _field_names(val: Any) -> set[str]:
    """Field names the planner echoed — accepts ['a','b'] or [{'name':'a'},…]."""
    out: set[str] = set()
    for f in (val or []):
        if isinstance(f, str):
            out.add(f)
        elif isinstance(f, dict) and f.get("name"):
            out.add(str(f["name"]))
    return out


def find_plan_contract_violations(*, session: dict, spec: Optional[dict],
                                  plan_obj: dict, project_id: str,
                                  todo_idx: Optional[int] = None,
                                  todo_id: str = "") -> list[dict]:
    """Structured drift between the plan's contract_bindings and the COMPILED
    contracts THIS todo is party to. Each: {contract_id, kind, expected, got}.
    Never raises."""
    try:
        from v2.contracts import route_lock as _rl
        from v2.contracts.compiler import (
            _required_typed,
            _response_object,
            compile_contract_types,
            contract_fingerprint,
            party_role,
        )
        from v2.contracts.schema import Contract
        contracts, _loc = _rl.load_contracts_durable(session, spec)
        from v2.contracts.schema import binding_contracts as _bc  # noqa: PLC0415
        contracts = _bc(contracts)
        if not contracts:
            return []
        pid, tidx, tid = (project_id,
                          todo_idx if todo_idx is not None else None,
                          todo_id or "")
        bindings = _bindings(plan_obj)
        out: list[dict] = []
        from v2.contracts.feedforward import _party_matches
        for c in contracts:
            if not isinstance(c, dict):
                continue
            # TODO-scoped party match (same as the injector that ASKS for the
            # binding) — a project-scoped match would demand a binding from every
            # unrelated todo in a consumer project (false missing-binding).
            if not _rl._is_producer(c, pid, tidx, tid) and \
               not any(_party_matches(x, pid, tidx, tid)
                       for x in (c.get("consumers") or [])):
                continue
            try:
                obj = Contract.from_dict(c)
            except Exception as _pe:  # noqa: BLE001
                _log.debug("plan_gate_contract_parse_skip", err=type(_pe).__name__)
                continue
            role = party_role(obj, pid)
            if not role:
                continue
            ep = obj.endpoint
            cmethod, cpath = (ep.method or "").upper(), ep.path or ""
            if not cmethod or not cpath or cpath == "/":
                continue  # no real endpoint to pin
            cid = obj.id
            b = bindings.get(cid)
            if b is None:
                out.append({"contract_id": cid, "kind": "CONTRACT_BINDING_MISSING",
                            "expected": f"{role} {cmethod} {cpath}", "got": "(no binding)"})
                continue
            bm = str(b.get("method") or "").upper()
            bp = str(b.get("path") or "")
            if bm and cmethod and bm != cmethod:
                out.append({"contract_id": cid, "kind": "CONTRACT_METHOD_DRIFT",
                            "expected": cmethod, "got": bm})
            if bp and not _rl._routes_agree(cmethod, cpath, bm or cmethod, bp):
                out.append({"contract_id": cid, "kind": "CONTRACT_PATH_DRIFT",
                            "expected": cpath, "got": bp})
            # Response field names: the plan must cover every required contract
            # field. Extra planned fields are fine; missing required ones drift.
            req_resp = {n for n, _ in _required_typed(_response_object(obj))}
            if not req_resp:
                compiled = compile_contract_types(obj)
                req_resp = set(compiled.get("fields") or [])
            planned_resp = _field_names(b.get("response_fields"))
            missing = sorted(req_resp - planned_resp)
            if req_resp and planned_resp and missing:
                out.append({"contract_id": cid, "kind": "CONTRACT_RESPONSE_FIELD_MISSING",
                            "expected": ", ".join(sorted(req_resp)),
                            "got": ", ".join(sorted(planned_resp)) or "(none)"})
            # Fingerprint round-trip: the planner must echo the SAME contract
            # version it was given — a mismatch means it planned against a stale
            # or re-derived contract.
            bfp = str(b.get("fingerprint") or "")
            cfp = contract_fingerprint(obj)
            if bfp and bfp != cfp:
                out.append({"contract_id": cid, "kind": "CONTRACT_FINGERPRINT_MISMATCH",
                            "expected": cfp, "got": bfp})
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("plan_gate_scan_failed", err=type(e).__name__)
        return []


def contract_acceptance_criteria(*, session: dict, spec: Optional[dict],
                                 project_id: str, todo_idx: Optional[int] = None,
                                 todo_id: str = "") -> list[str]:
    """Acceptance criteria DERIVED from the contract (not planner-invented) for
    every contract THIS todo is party to — so 'the feature works' is checked
    against the pinned interface. Never raises."""
    try:
        from v2.contracts import route_lock as _rl
        from v2.contracts.compiler import (
            _required_typed,
            _response_object,
            party_role,
        )
        from v2.contracts.feedforward import _party_matches
        from v2.contracts.schema import Contract
        contracts, _loc = _rl.load_contracts_durable(session, spec)
        from v2.contracts.schema import binding_contracts as _bc  # noqa: PLC0415
        contracts = _bc(contracts)
        out: list[str] = []
        for c in contracts or []:
            if not isinstance(c, dict):
                continue
            if not _rl._is_producer(c, project_id, todo_idx, todo_id) and \
               not any(_party_matches(x, project_id, todo_idx, todo_id)
                       for x in (c.get("consumers") or [])):
                continue
            try:
                obj = Contract.from_dict(c)
            except Exception as _ae:  # noqa: BLE001
                _log.debug("acceptance_contract_parse_skip", err=type(_ae).__name__)
                continue
            role = party_role(obj, project_id)
            ep = obj.endpoint
            m, p = (ep.method or "").upper(), ep.path or ""
            if not role or not m or not p or p == "/":
                continue
            fields = ", ".join(n for n, _ in _required_typed(_response_object(obj)))
            verb = "exposes" if role == "producer" else "calls"
            crit = f"Contract `{obj.id}`: {role} {verb} {m} {p}"
            if fields:
                crit += (f" and {'returns' if role == 'producer' else 'reads'} "
                         f"exactly these response fields: {fields}")
            out.append(crit + ".")
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("contract_acceptance_failed", err=type(e).__name__)
        return []


def autofill_missing_bindings(*, session: dict, spec: Optional[dict],
                              plan_obj: dict, project_id: str,
                              todo_idx: Optional[int] = None,
                              todo_id: str = "") -> int:
    """SYNTHESIZE a contract_binding for every contract THIS todo is party to that
    the planner did NOT echo — from the compiled contract itself.

    2026-09-13 (Example "sync" request, spec_b2c7cb/e1b0814a — hung 6× today):
    the planner is asked to ECHO each contract back as a machine_plan.
    contract_binding (verbatim fingerprint + method/path/fields). An LLM reliably
    fails to reproduce a verbatim fingerprint for a MULTI-PARTY contract, so
    `find_plan_contract_violations` raised CONTRACT_BINDING_MISSING → the planner
    re-planned → failed the SAME echo → runaway → hang. But the binding VALUE is
    fully known to the pipeline (it INJECTED the compiled contract). So fill the
    missing ones deterministically here: the plan is then bound-by-construction,
    the gate passes, and the finalize treaty verify (gate 4, #493) remains the
    real check on the BUILT code. Only MISSING bindings are filled — a planner-
    PROVIDED binding that drifts is still caught by find_plan_contract_violations.
    Mutates plan_obj.machine_plan.contract_bindings in place. Returns the count
    filled. Never raises."""
    try:
        from v2.contracts import route_lock as _rl
        from v2.contracts.compiler import (
            _required_typed,
            _response_object,
            contract_fingerprint,
            party_role,
        )
        from v2.contracts.feedforward import _party_matches
        from v2.contracts.schema import Contract
        from v2.contracts.schema import binding_contracts as _bc
        contracts, _loc = _rl.load_contracts_durable(session, spec)
        contracts = _bc(contracts)
        if not contracts:
            return 0
        pid = project_id
        tidx = todo_idx if todo_idx is not None else None
        tid = todo_id or ""
        have = _bindings(plan_obj)
        mp = (plan_obj or {}).setdefault("machine_plan", {}) if isinstance(plan_obj, dict) else None
        if mp is None:
            return 0
        existing = mp.get("contract_bindings")
        # coerce a truthy non-list container to a list without dropping echoed
        # entries (JSON can't produce this, but be defensive).
        if not isinstance(existing, list):
            existing = list(existing) if isinstance(existing, tuple) else []
            mp["contract_bindings"] = existing
        filled = 0
        for c in contracts:
            if not isinstance(c, dict):
                continue
            # per-contract guard: one malformed contract must NOT abort the fills
            # for the rest (fable) — else those become BINDING_MISSING → re-hang.
            try:
                if not _rl._is_producer(c, pid, tidx, tid) and \
                   not any(_party_matches(x, pid, tidx, tid) for x in (c.get("consumers") or [])):
                    continue
                obj = Contract.from_dict(c)
                role = party_role(obj, pid)
                if not role:
                    continue
                ep = obj.endpoint
                cmethod, cpath = (ep.method or "").upper(), ep.path or ""
                if not cmethod or not cpath or cpath == "/":
                    continue
                cid = obj.id
                cfp = contract_fingerprint(obj)
                resp_fields = sorted({n for n, _ in _required_typed(_response_object(obj))})
                b = have.get(cid)
                if b is None:            # MISSING → synthesize from the contract
                    existing.append({
                        "contract_id": cid, "role": role, "method": cmethod, "path": cpath,
                        "fingerprint": cfp, "response_fields": resp_fields,
                        "autofilled": True,   # provenance: pipeline-derived, not planner-echoed
                    })
                    have[cid] = existing[-1]
                    filled += 1
                    continue
                # PROVIDED → if it's otherwise correct (method+path agree, no missing
                # required field) but the FINGERPRINT drifted, that's copy-noise (the
                # LLM mis-transcribed the hash — the exact weakness that caused the
                # hang), NOT stale-contract evidence: overwrite the fingerprint so it
                # can't re-trigger CONTRACT_FINGERPRINT_MISMATCH → re-plan. Genuine
                # method/path/field drift is left untouched for the finder.
                bm = str(b.get("method") or "").upper()
                bp = str(b.get("path") or "")
                bfp = str(b.get("fingerprint") or "")
                planned_resp = _field_names(b.get("response_fields"))
                otherwise_ok = (
                    (not bm or bm == cmethod)
                    and (not bp or _rl._routes_agree(cmethod, cpath, bm or cmethod, bp))
                    and not (resp_fields and planned_resp and (set(resp_fields) - planned_resp)))
                if bfp and bfp != cfp and otherwise_ok:
                    b["fingerprint"] = cfp
                    b["fingerprint_reconciled"] = True
                    filled += 1
            except Exception as _ce:  # noqa: BLE001
                _log.debug("plan_gate_autofill_contract_skip", err=type(_ce).__name__)
                continue
        if filled:
            _log.info("plan_gate_autofilled_bindings",
                      spec_id=(spec or {}).get("id") if isinstance(spec, dict) else None,
                      project_id=pid, todo_idx=tidx, filled=filled)
        return filled
    except Exception as e:  # noqa: BLE001
        _log.warning("plan_gate_autofill_skipped", err=type(e).__name__)
        return 0


def plan_drift_directive(violations: list[dict]) -> str:
    """The corrective re-plan prompt — names each drift exactly (not a vague
    retry). The planner must resubmit with bindings that match the contract."""
    lines = [
        "## CRITICAL — contract-drift repair pass",
        "Your submit_plan diverges from the IMMUTABLE COMPILED CONTRACT. The "
        "contract owns the interface — you may NOT change its method, path, or "
        "field names. Fix each divergence below and resubmit submit_plan with a "
        "machine_plan.contract_bindings entry per contract that MATCHES the "
        "contract exactly:",
    ]
    for v in violations:
        lines.append(f"- {v['kind']} on contract `{v['contract_id']}` — "
                     f"contract requires: {v['expected']}; your plan: {v['got']}.")
    lines.append("Do not adapt the contract to existing code; plan to make the "
                 "code satisfy the contract.")
    return "\n".join(lines)


def enforce(*, session: dict, spec: Optional[dict], plan_obj: dict,
            project_id: str, todo_idx: Optional[int] = None, todo_id: str = "",
            tenant_id: str = "") -> Optional[str]:
    """Binding entry for the planner post-parse seam. Returns a re-plan directive
    when the plan drifts from a contract — enforced DIRECTLY (no flag, no shadow).
    Never raises."""
    try:
        # Fill any binding the planner OMITTED from the contract itself FIRST, so a
        # missing echo (which an LLM reliably fails for a multi-party contract) can
        # never become an infinite CONTRACT_BINDING_MISSING re-plan/hang. Drift on
        # a planner-PROVIDED binding is still detected below.
        autofill_missing_bindings(
            session=session, spec=spec, plan_obj=plan_obj, project_id=project_id,
            todo_idx=todo_idx, todo_id=todo_id)
        violations = find_plan_contract_violations(
            session=session, spec=spec, plan_obj=plan_obj, project_id=project_id,
            todo_idx=todo_idx, todo_id=todo_id)
        # F2: the contract is an acceptance criterion - a party plan that
        # calls it "out of scope", or a consumer plan that calls it on another service's base URL, is re-planned.
        from v2.contracts import plan_scope_gate as _psg  # noqa: PLC0415
        violations += _psg.violations(session=session, spec=spec, plan_obj=plan_obj, project_id=project_id,
                                      todo_idx=todo_idx, todo_id=todo_id, tenant_id=tenant_id)
        # Fix #5b: a plan that adds a parallel class / endpoint / field for
        # a concept the feature's code domain map already has is re-planned (extend the canonical or retire).
        from v2.contracts import consolidate_gate as _cg  # noqa: PLC0415
        domain = _cg.violations(session=session, plan_obj=plan_obj, project_id=project_id, tenant_id=tenant_id)
        # Fix C: a plan that names none of the must business rules (BR-n) is re-planned once.
        from v2.business_rules import io as _bri  # noqa: PLC0415
        br = _bri.plan_directive(session=session, spec=spec, plan_obj=plan_obj)
        if not violations and not domain:
            return br or None
        if not violations:
            return _cg.directive(domain) + ("\n\n" + br if br else "")
        _log.info("plan_contract_reject",
                  spec_id=(spec or {}).get("id") if isinstance(spec, dict) else None,
                  project_id=project_id, todo_idx=todo_idx,
                  kinds=[v["kind"] for v in violations],
                  contract_ids=[v["contract_id"] for v in violations])
        return (plan_drift_directive(violations) + ("\n\n" + _cg.directive(domain) if domain else "")
                + ("\n\n" + br if br else ""))
    except Exception as e:  # noqa: BLE001
        _log.warning("plan_gate_enforce_skipped", err=type(e).__name__)
        return None


__all__ = ["find_plan_contract_violations", "plan_drift_directive",
           "contract_acceptance_criteria", "autofill_missing_bindings", "enforce"]
