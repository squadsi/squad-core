"""v2/agents/spec_recovery.py — what spec_gen does when ITS OWN spec fails validation
(forensic-specgen 2026-11-08, session clar_224fce25b7de9a2b, deploy 4).

Incident: Sonnet's first spec had a DAG cycle (todo 1<->2) -> the single corrective
re-prompt was sent WITHOUT the submit_spec tool -> the model wrote the tool call as
plain text ('<invoke name="submit_spec">…') -> unparseable -> the chain walked to a
model whose spec listed a project as role=edit with no todo -> hard reject -> the
customer was asked to "specify which project" for a request that was specific.
Every step was on OUR side.

Kept out of the frozen generate_spec (the old inline re-prompt block moved here):

  specgen-retry-tool (default on)
    * the corrective re-prompt passes the SAME submit_spec tool as the first call;
    * a submit_spec call written as plain text / JSON in the reply is accepted
      (parse_textual_tool_call — also used by v2/brain_attempt for every attempt).
  specgen-orphan-demote (default on)
    * dependency cycle -> deterministic break: drop the explicit dag edge that points
      BACK (a later todo gating an earlier one), with an explanation on the spec; if the
      cycle has no explicit edge (contracts / project order only) -> one extra corrective
      retry with the validator error fed back;
    * project marked role=edit with no todo -> demoted to role=reference (it is no longer
      advertised as affected) instead of rejecting the customer.

Every outcome records ONE telemetry row (costs, kind=misc, 0 cents, stage
spec_generation, metadata: outcome, reason key, repairs, models tried) and the reject
detail rides the llm_decisions row (decision._reject).

Rollback: specgen-retry-tool off and/or specgen-orphan-demote off (legacy: one
tool-less retry, then reject).
"""
from __future__ import annotations

import json
import re
from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.spec_recovery")

_OFF = ("off", "false", "0", "no")


# ── 1. a tool call written as text ───────────────────────────────────────────

TEXTUAL_TOOL_NAMES = frozenset({"submit_spec"})
_INVOKE_RX = re.compile(
    r"<invoke\s+name\s*=\s*[\"'](?P<name>[A-Za-z_]\w*)[\"']\s*>(?P<body>.*?)(?:</invoke>|\Z)", re.S)
_PARAM_RX = re.compile(
    r"<parameter\s+name\s*=\s*[\"'](?P<k>[^\"']+)[\"']\s*>(?P<v>.*?)</parameter>", re.S)
_ARG_KEYS = ("input", "arguments", "args", "parameters")
_NUM_RX = re.compile(r"-?\d+(\.\d+)?")


_MISS = object()


def _decode(txt: str, at: int = 0, dec: json.JSONDecoder = json.JSONDecoder()):
    """(obj, end) of the JSON value starting at 'at', or (_MISS, at)."""
    try:
        return dec.raw_decode(txt, at)
    except ValueError as e:
        _log.debug("spec_recovery.not_json", at=at, error=str(e)[:60])
        return _MISS, at


def _coerce(v: str) -> Any:
    s = (v or "").strip()
    if s[:1] in ("[", "{") or s in ("true", "false", "null") or _NUM_RX.fullmatch(s):
        obj, end = _decode(s)
        return s if obj is _MISS or s[end:].strip() else obj
    return s


def _json_objects(txt: str, limit: int = 6):
    i, n = 0, 0
    while n < limit:
        i = txt.find("{", i)
        if i < 0:
            return
        obj, end = _decode(txt, i)
        if obj is _MISS:
            i += 1
            continue
        n += 1
        yield obj
        i = end


def _args_of(obj: Any, names: frozenset) -> dict:
    if not isinstance(obj, dict):
        return {}
    fn = obj.get("function") if isinstance(obj.get("function"), dict) else {}
    name = obj.get("name") or obj.get("tool") or obj.get("tool_name") or fn.get("name")
    if name not in names:
        return {}
    for src in (obj, fn):
        for k in _ARG_KEYS:
            a = src.get(k)
            if isinstance(a, str):
                a = _decode(a.strip())[0]
            if isinstance(a, dict) and a:
                return a
    return {}


def parse_textual_tool_call(raw: str, names: frozenset = TEXTUAL_TOOL_NAMES) -> dict:
    """The args of a 'names' tool call the model WROTE as text instead of calling it:
    '<invoke name="submit_spec"><parameter name="intent">…' or a JSON wrapper
    ({"name": "submit_spec", "input"|"arguments": {...}}, OpenAI function shape).
    {} when there is none (or specgen-retry-tool off). Pure, never raises."""
    if not raw:
        return {}
    try:
        for m in _INVOKE_RX.finditer(raw):
            if m.group("name") in names:
                args = {p.group("k"): _coerce(p.group("v")) for p in _PARAM_RX.finditer(m.group("body"))}
                if args:
                    return args
        for obj in _json_objects(raw):
            calls = obj.get("tool_calls") if isinstance(obj, dict) else None
            for cand in [obj, *(calls if isinstance(calls, list) else [])]:
                args = _args_of(cand, names)
                if args:
                    return args
    except Exception as e:  # noqa: BLE001
        _log.warning("spec_recovery.textual_parse_failed", error=type(e).__name__)
    return {}


# ── 2. deterministic repairs ─────────────────────────────────────────────────

_ORPHAN_RX = re.compile(r"spec_edit_project_without_todo: project\(s\) (?P<pids>.+?) are marked")
_KEY_RX = re.compile(r"\s*([a-z_]{6,60})[:\s]")


def reason_key(reason: str) -> str:
    """Stable telemetry key for a validator reason."""
    s = (reason or "").lower()
    for key, needle in (("dag_cycle", "would create a cycle"),
                        ("edit_project_without_todo", "spec_edit_project_without_todo"),
                        ("multi_project_requires_contracts", "multi_project_requires_contracts"),
                        ("unknown_project", "unknown project"),
                        ("unparseable", "unparseable"),
                        ("dag_out_of_range", "out of range")):
        if needle in s:
            return key
    m = _KEY_RX.match(s)
    return m.group(1) if m else ("other" if s else "")


def _note(spec: dict, text: str) -> None:
    spec.setdefault("spec_repairs", []).append(text)


def cycle_back_edges(spec: dict) -> list:
    """PURE. The explicit dag edges to drop so contracts + dag + project order resolve,
    computed on the spec AS THE VALIDATOR SAW IT (hardened todos). Per cycle the edge
    that points BACK (prerequisite after dependent) is chosen, else the last explicit
    edge on the cycle. [] when nothing can be dropped (a contracts / project-order-only
    cycle is left for the corrective retry)."""
    from v2.contracts import Contract, TodoDep, resolve_dag  # noqa: PLC0415
    from v2.contracts.dag import ContractCycle  # noqa: PLC0415
    dag = [dict(e) for e in (spec.get("dag") or []) if isinstance(e, dict)]
    todos = spec.get("todos") or []
    contracts = [Contract.from_dict(c) for c in (spec.get("contracts") or []) if isinstance(c, dict)]
    dropped: list = []
    for _ in range(len(dag) + 1):
        try:
            resolve_dag(todos, contracts=contracts, explicit_deps=[TodoDep.from_dict(e) for e in dag])
            return dropped
        except ContractCycle as cy:
            cyc = [int(x) for x in (cy.cycle or [])]
            _log.info("spec_recovery.cycle_found", cycle=cyc[:12], explicit_edges=len(dag))
            on_cycle = set(zip(cyc, cyc[1:])) | set(zip(cyc[1:], cyc))
            cand = [i for i, e in enumerate(dag)
                    if (int(e.get("prerequisite", -1)), int(e.get("dependent", -1))) in on_cycle]
            if not cand:
                return []
            back = [i for i in cand if int(dag[i].get("prerequisite", -1)) > int(dag[i].get("dependent", -1))]
            dropped.append(dag.pop((back or cand)[-1]))
    return []


def _edge(e: dict) -> tuple:
    return int(e.get("prerequisite", -1)), int(e.get("dependent", -1))


def drop_edges(raw: dict, edges: list) -> list:
    """Remove each edge (by value) once from raw['dag'], with an explanation."""
    dag = list(raw.get("dag") or [])
    done = []
    for e in edges:
        for i, x in enumerate(dag):
            if isinstance(x, dict) and _edge(x) == _edge(e):
                done.append(dag.pop(i))
                _note(raw, f"dependency todo {e.get('prerequisite')} -> todo {e.get('dependent')} dropped: "
                           "it closed a dependency cycle (a later step cannot gate an earlier one)")
                break
    if done:
        raw["dag"] = dag
    return done


def demote_orphans(raw: dict, reason: str) -> list:
    """role=edit projects the validator found without a todo -> role=reference."""
    m = _ORPHAN_RX.search(reason or "")
    projects = raw.get("projects") if isinstance(raw.get("projects"), dict) else {}
    if not m or not projects:
        return []
    done = []
    for pid in (p.strip() for p in m.group("pids").split(",")):
        info = projects.get(pid)
        if isinstance(info, dict) and str(info.get("role") or "").strip().lower() == "edit":
            info["role"] = "reference"
            done.append(pid)
            _note(raw, f"project {pid} demoted edit -> reference: no step changes it")
    return done


def deterministic_repair(raw: dict, seen: dict, reason: str, validate: Callable, *, demote: bool,
                         actions: list) -> tuple:
    """Repair what can be repaired without an LLM call. 'raw' = the spec as the model
    emitted it (repairs are applied HERE — the validator hardens in place and is not
    idempotent on its own output), 'seen' = the validator's hardened copy (cycle indices
    are computed on it). Each fix re-validates a FRESH copy of raw.
    Returns (ok, reason, hardened_spec). Never raises."""
    import copy  # noqa: PLC0415
    ok = False
    for _ in range(4):
        key = reason_key(reason)
        try:
            if key == "dag_cycle":
                if not drop_edges(raw, cycle_back_edges(seen)):
                    break
                actions.append("cycle_break")
            elif key == "edit_project_without_todo" and demote:
                if not demote_orphans(raw, reason):
                    break
                actions.append("orphan_demote")
            else:
                break
            seen = copy.deepcopy(raw)
            ok, reason = validate(seen)
        except Exception as e:  # noqa: BLE001
            _log.warning("spec_recovery.repair_failed", key=key, error=f"{type(e).__name__}: {str(e)[:120]}")
            break
        if ok:
            break
    return ok, reason, seen


# ── 3. the recovery flow (was generate_spec's inline single re-prompt) ───────

def _parse_retry(retry: dict, capture: dict, parse_json: Callable) -> dict:
    if capture:
        from v2.tool_schemas import reconstruct_spec_json  # noqa: PLC0415
        return reconstruct_spec_json(capture)
    parsed = retry.get("parsed") or {}
    raw = retry.get("raw") or ""
    if raw and (not parsed or _args_of(parsed, TEXTUAL_TOOL_NAMES)):
        parsed = parse_textual_tool_call(raw) or parse_json(raw)
    return parsed or {}


def _corrective_prompt(user_prompt: str, reason: str) -> str:
    return user_prompt + (
        "\n\n## CORRECTION REQUIRED — SPEC VALIDATION FAILED\n" + reason
        + "\n\nFix EXACTLY this and return the full corrected spec"
        + " by calling the submit_spec tool."
        + " Do not explain.")


def recover_invalid_spec(*, parsed: dict, reason: str, result: dict, user_prompt: str,
                         validate: Callable, llm_call: Callable, parse_json: Callable,
                         only_missing_contracts: Callable, tools: Optional[list],
                         session_id: str = "", raw: Optional[dict] = None,
                         tenant_id: str = "") -> tuple:
    """generate_spec's validation-failure branch. 'parsed' = the validator's (hardened,
    failed) spec, 'raw' = a copy of it as the model emitted it. 'validate(spec)' hardens
    in place and returns (ok, reason). 'llm_call(user_prompt, tools, capture)' runs one
    spec_generation chain walk. Mutates 'result' (tokens, raw, tried, degrade flags,
    spec_recovery / spec_reject). Returns (spec, reject_reason): "" = accepted."""
    import copy  # noqa: PLC0415
    actions: list = []
    tried: list = list(result.get("tried") or [])
    first_key = reason_key(reason)
    demote = True
    first_raw = copy.deepcopy(raw if isinstance(raw, dict) else parsed)
    if demote:   # free fixes first: a cycle needs no LLM call
        ok, r1, seen = deterministic_repair(first_raw, parsed, reason, validate, demote=False, actions=actions)
        if ok:
            return _accept(seen, result, actions, first_key, tried, (session_id, tenant_id), "repaired_first")
        if actions:
            parsed, reason = seen, r1
    candidates = [(first_raw, parsed, reason)]
    rounds, max_rounds = 0, 1
    while rounds < max_rounds:
        rounds += 1
        use_tools = tools if tools else None
        _log.info("spec_recovery.reprompt", sid=(session_id or "")[:12], round=rounds,
                  reason=reason_key(reason), with_tool=bool(use_tools))
        capture: dict = {}
        retry = llm_call(_corrective_prompt(user_prompt, reason), use_tools,
                         capture if use_tools else None) or {}
        for k in ("in_tokens", "out_tokens", "latency_ms"):
            result[k] = int(result.get(k, 0) or 0) + int(retry.get(k, 0) or 0)
        tried += list(retry.get("tried") or [])
        rp = _parse_retry(retry, capture, parse_json)
        if not rp:
            continue
        rp_raw = copy.deepcopy(rp)
        ok, r = validate(rp)
        if not ok and only_missing_contracts(r):
            result["raw"] = retry.get("raw") or result.get("raw")
            return _degrade_contracts(rp, result, actions, first_key, tried, (session_id, tenant_id))
        if not ok and demote:
            ok, r, rp = deterministic_repair(rp_raw, rp, r, validate, demote=True, actions=actions)
            if not ok and reason_key(r) == "dag_cycle" and max_rounds == 1:
                max_rounds = 2   # one extra corrective round with the validator error fed back
        if ok:
            result["raw"] = retry.get("raw") or result.get("raw")
            return _accept(rp, result, actions + ["reprompt"], first_key, tried, (session_id, tenant_id),
                           "retry_repaired" if actions else "retry_ok")
        candidates.append((rp_raw, rp, r))
        reason = r
    if demote:   # never reject the customer for an orphan project we can demote
        for c_raw, c_seen, r in reversed(candidates):
            ok, _r2, seen = deterministic_repair(c_raw, c_seen, r, validate, demote=True, actions=actions)
            if ok:
                return _accept(seen, result, actions, first_key, tried, (session_id, tenant_id), "demoted")
    result["tried"] = tried
    _c_raw, final_spec, final_reason = candidates[-1]
    result["spec_reject"] = {"origin": "validator", "reason_key": reason_key(final_reason),
                             "first_reason_key": first_key, "repairs": actions,
                             "rounds": rounds, "tried": tried}
    record_telemetry(result, outcome="spec_rejected", session_id=session_id, tenant_id=tenant_id)
    return final_spec, final_reason or reason


def _accept(spec: dict, result: dict, actions: list, first_key: str, tried: list,
            ids: tuple, how: str) -> tuple:
    session_id, tenant_id = ids
    result["tried"] = tried
    result["spec_recovery"] = {"how": how, "first_reason_key": first_key, "repairs": list(actions),
                               "tried": tried}
    _log.info("spec_recovery.accepted", sid=(session_id or "")[:12], how=how,
              first_reason=first_key, repairs=list(actions))
    record_telemetry(result, outcome="spec_recovered", session_id=session_id, tenant_id=tenant_id)
    return spec, ""


def _degrade_contracts(spec: dict, result: dict, actions: list, first_key: str, tried: list,
                       ids: tuple) -> tuple:
    """I1 degrade (2026-07-09, prod 8a50d8f7) — moved from generate_spec: a retry whose
    SOLE remaining error is missing contracts ships; the finalize cross-project
    enforce+repair net backstops (the contract gate never rejects the customer)."""
    from v2.agents.spec_generator import _spec_distinct_edit_projects  # noqa: PLC0415
    spec["contracts_degraded"] = True
    result["contracts_degraded"] = True
    from observability.logging import get_logger  # noqa: PLC0415 — resolved at call time (tests patch it)
    get_logger("squadcode.spec_gen").warning("spec_gen_degraded_no_contracts",
                 reason="multi-project spec shipped without contracts; finalize enforce-repair will backstop",
                 session_id=(ids[0] or "")[:12], projects=len(_spec_distinct_edit_projects(spec)))
    return _accept(spec, result, actions + ["reprompt", "contracts_degraded"], first_key, tried,
                   ids, "contracts_degraded")


# ── 4. telemetry ─────────────────────────────────────────────────────────────

def telemetry_meta(result: dict, outcome: str) -> dict:
    """costs.metadata of the spec_generation outcome row (shape pinned by tests)."""
    det = result.get("spec_reject") or result.get("spec_recovery") or {}
    return {"stage": "spec_generation", "outcome": outcome,
            "reason_key": det.get("reason_key") or det.get("first_reason_key") or "",
            "first_reason_key": det.get("first_reason_key") or "",
            "repairs": list(det.get("repairs") or []), "how": det.get("how") or "",
            "tried": list(det.get("tried") or [])[:12]}


def record_telemetry(result: dict, *, outcome: str, session_id: str = "", tenant_id: str = "") -> None:
    """ONE zero-cost costs row (kind=misc, stage=spec_generation). Never raises."""
    meta = telemetry_meta(result, outcome)
    try:
        from cost.meter import charge  # noqa: PLC0415
        charge(session_id=session_id or None, tenant_id=tenant_id or None, kind="misc",
               model=result.get("model") or None, amount_cents=0, stage="spec_generation", metadata=meta)
    except Exception as e:  # noqa: BLE001
        _log.warning("spec_recovery.telemetry_failed", error=type(e).__name__)
    _log.info("spec_gen_outcome", sid=(session_id or "")[:12], **meta)


def reject_decision(result: dict) -> dict:
    """The llm_decisions decision._reject block (shape pinned by tests)."""
    rj = result.get("spec_reject") or {}
    return {"origin": rj.get("origin", "validator"), "reason_key": rj.get("reason_key", ""),
            "first_reason_key": rj.get("first_reason_key", ""), "repairs": rj.get("repairs", []),
            "rounds": rj.get("rounds", 0), "tried": rj.get("tried", [])}
