"""Consumer parties judged at REPO / PR level.

A contract may name several consumer parties in the SAME project - the same
repo, so the same PR (acmeapp#100: steps 7 and 8 both consumers of
funnel_structure_get). Only step 7 calls the endpoint
(src/app/services/funnel.service.ts:501); step 8 renders what step 7 fetched.
Judged per party, step 8 read unverifiable / no_facts and became contract
problem #1 on the card - a false positive: at PR level the route HOLDS.

Rule (pure): a consumer party whose own facts carry no call agreeing with the
contract route is SATISFIED when a sibling consumer party of the same contract
in the same project - or any other step of the same project (= the same PR) - emits one (resolve.routes_agree, the one shared rule).
The sibling keeps its own row (a sibling's divergence is never copied onto the
party). Default ON; contract-party-pr-scope off = per-party judging.
Never raises.
"""
from __future__ import annotations

from typing import Callable

from observability.logging import get_logger

_log = get_logger("squadcode.contracts.party_scope")
_OFF = ("off", "false", "0", "no", "disabled")


def on() -> bool:
    return True


def _get(party, mapping) -> dict:
    if party is None or not isinstance(mapping, dict):
        return {}
    if getattr(party, "todo_id", "") and party.todo_id in mapping:
        return mapping.get(party.todo_id) or {}
    return mapping.get(getattr(party, "todo_idx", None)) or {}


def _key(party) -> str:
    from .schema import party_stable_key  # noqa: PLC0415
    return party_stable_key(party)


def _default_extract(diff: dict, project) -> list:
    from .registry import consumer_facts_for_diff  # noqa: PLC0415
    return consumer_facts_for_diff(diff, project)


def _named(facts) -> list:
    from .resolve import is_param_only_path  # noqa: PLC0415
    return [f for f in (facts or []) if getattr(f, "url", "")
            and not is_param_only_path(getattr(f, "url", "") or "")]


def agreeing(facts, method: str, path: str):
    """The first fact that calls (method, path) under the shared rule, or None."""
    from .resolve import routes_agree  # noqa: PLC0415
    for f in _named(facts):
        if routes_agree(str(method or "").upper(), str(path or ""),
                        (getattr(f, "method", "") or "").upper(), getattr(f, "url", "") or ""):
            return f
    return None


def party_facts(party, *, todo_diffs: dict | None, todo_projects: dict | None,
                full_files: dict | None = None, extract: Callable | None = None) -> list:
    """One consumer party's judgeable facts: its diff, else its full current files
    (the same fallback STEP C uses when the hunk alone names no route)."""
    ex = extract or _default_extract
    diff = _get(party, todo_diffs or {})
    proj = _get(party, todo_projects or {}) or None
    facts = _named(ex(diff, proj)) if diff else []
    if not facts and full_files:
        from .full_files import strip_repo  # noqa: PLC0415
        full = {k: v for k, v in strip_repo(_get(party, full_files)).items() if isinstance(v, str) and v}
        facts = _named(ex(full, proj)) if full else []
    return facts


def siblings(contract, cons) -> list:
    """The OTHER consumer parties of contract bound to the same project as cons."""
    pid = str(getattr(cons, "project_id", "") or "")
    if not pid:
        return []
    me = _key(cons)
    return [s for s in (getattr(contract, "consumers", None) or ())
            if s is not None and str(getattr(s, "project_id", "") or "") == pid and _key(s) != me]


def merged_consumer_facts(contract, cons, *, todo_diffs: dict | None, todo_projects: dict | None,
                          full_files: dict | None = None, extract: Callable | None = None) -> list:
    """Union of the consumer facts of every consumer party of contract in the same
    project as cons (cons first). Offline replay entry point."""
    out: list = []
    for p in [cons] + siblings(contract, cons):
        out.extend(party_facts(p, todo_diffs=todo_diffs, todo_projects=todo_projects,
                               full_files=full_files, extract=extract))
    return out


def same_pr_steps(cons, todo_diffs: dict | None, todo_projects: dict | None) -> list:
    """Every OTHER step (todo id key) of the same project as cons - one branch / PR per project, so any
    step of the PR may carry the call (S-AKXQ8J: the structure call landed in a non-party step's commit)."""
    pid = str(getattr(cons, "project_id", "") or "")
    me = {getattr(cons, "todo_id", "") or "", getattr(cons, "todo_idx", None)}
    out = []
    for k in (todo_diffs or {}):
        if not isinstance(k, str) or k.startswith("idx:") or k in me:
            continue
        p = (todo_projects or {}).get(k)
        if isinstance(p, dict) and str(p.get("id") or "") == pid:
            out.append(k)
    return out


def _step_facts(key: str, todo_diffs, todo_projects, full_files, extract) -> list:
    ex = extract or _default_extract
    diff = (todo_diffs or {}).get(key) or {}
    proj = (todo_projects or {}).get(key) or None
    facts = _named(ex(diff, proj)) if diff else []
    if not facts and full_files and (full_files or {}).get(key):
        from .full_files import strip_repo  # noqa: PLC0415
        full = {k: v for k, v in strip_repo(full_files.get(key) or {}).items() if isinstance(v, str) and v}
        facts = _named(ex(full, proj)) if full else []
    return facts


def _candidates(contract, cons, todo_diffs, todo_projects, full_files, extract):
    """(sibling, facts): the contract's other same-project consumer parties first, then any other step of the
    same PR. Lazily evaluated."""
    seen = set()
    for sib in siblings(contract, cons):
        seen.add(getattr(sib, "todo_id", "") or "")
        yield sib, party_facts(sib, todo_diffs=todo_diffs, todo_projects=todo_projects,
                               full_files=full_files, extract=extract)
    for k in same_pr_steps(cons, todo_diffs, todo_projects):
        if k not in seen:
            yield k, _step_facts(k, todo_diffs, todo_projects, full_files, extract)


def sibling_cover(contract, cons, own_facts, method: str, path: str, *, todo_diffs: dict | None,
                  todo_projects: dict | None, full_files: dict | None = None,
                  extract: Callable | None = None, out: dict | None = None, where: str = "") -> dict | None:
    """{contract_id, party_key, sibling, evidence, ...} when cons itself calls nothing
    agreeing with (method, path) but a same-project sibling consumer party does: the
    caller then emits NO row for cons (the sibling's own row, if any, stays). Else None."""
    try:
        if agreeing(own_facts, method, path) is not None:
            return None
        for sib, facts in _candidates(contract, cons, todo_diffs, todo_projects, full_files, extract):
            f = agreeing(facts, method, path)
            if f is None:
                continue
            ev = (f"{(getattr(f, 'method', '') or '').upper()} {getattr(f, 'url', '')} at "
                  f"{getattr(f, 'file_path', '') or '?'}:{getattr(f, 'line_no', 0) or 0}")
            rec = {"contract_id": getattr(contract, "id", ""), "party_key": _key(cons),
                   "sibling": sib if isinstance(sib, str) else _key(sib), "project_id": str(getattr(cons, "project_id", "") or ""),
                   "evidence": ev[:200], "where": where}
            if isinstance(out, dict):
                out.setdefault("party_scoped", []).append(rec)
            _log.info("contract_party_pr_scope", contract=str(rec["contract_id"])[:60],
                      party=rec["party_key"][:40], sibling=rec["sibling"][:40],
                      evidence=rec["evidence"][:160], where=where)
            return rec
    except Exception as e:  # noqa: BLE001
        _log.warning("contract_party_pr_scope_failed", error=str(e)[:160], where=where)
    return None


def drop_covered_rows(rows: list | None, contracts: list | None, todo_diffs: dict | None,
                      todo_projects: dict | None = None, full_files: dict | None = None) -> list:
    """Card-side net: an UNKNOWN consumer row (unverifiable / no_facts / param-only;
    never a checker error, never a proven row) of a party whose same-project sibling
    calls the contract route is not a residual. Proven rows are never touched."""
    rows = list(rows or [])
    if not rows or not contracts:
        return rows
    try:
        from .schema import Contract  # noqa: PLC0415
        by_id: dict = {}
        for c in contracts or []:
            if isinstance(c, dict) and c.get("id"):
                try:
                    by_id[str(c["id"])] = Contract.from_dict(c)
                except Exception as e:  # noqa: BLE001
                    _log.debug("party_scope_contract_parse_failed", error=str(e)[:100])
        keep: list = []
        for r in rows:
            if not (isinstance(r, dict) and r.get("unverifiable") and not r.get("checker_error")
                    and str(r.get("side") or ("consumer" if r.get("consumer_party") else "")) == "consumer"):
                keep.append(r)
                continue
            c = by_id.get(str(r.get("contract_id") or ""))
            pk = str(r.get("party_key") or r.get("consumer_party") or "")
            cons = next((x for x in (getattr(c, "consumers", None) or ()) if x and _key(x) == pk), None)
            ep = getattr(c, "endpoint", None)
            if cons is None or ep is None or not sibling_cover(
                    c, cons, [], ep.method, ep.path, todo_diffs=todo_diffs, todo_projects=todo_projects,
                    full_files=full_files, where="card"):
                keep.append(r)
        return keep
    except Exception as e:  # noqa: BLE001
        _log.warning("contract_party_pr_scope_rows_failed", error=str(e)[:160])
        return rows


__all__ = ["agreeing", "drop_covered_rows", "merged_consumer_facts", "on", "party_facts",
           "same_pr_steps", "sibling_cover", "siblings"]
