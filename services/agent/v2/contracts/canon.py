"""Contract CANONICALIZATION at lock-on-validate (2026-09-06 audit, PR #461).

Spec-gen's `_validate_spec_json` used to hand the model's contract dicts to
`schema.validate_contracts` verbatim and then flip `proposed`→`locked`. Every
downstream layer (planner LAW, route_lock, feedforward, finalize, registry)
then read whatever shape the model happened to emit:

  • `type` missing            → Contract.from_dict defaulted it, the persisted
                                 dict did not — readers checking `c["type"]`
                                 saw None and skipped the contract.
  • `boundary` + `endpoint`   → two sources of truth; from_dict trusted
                                 `boundary`, `_ground_contracts` rewrote
                                 `endpoint` → they diverged after grounding.
  • `post` / `Post`           → from_dict upper-cased for validation only; the
                                 persisted dict kept the model's casing.
  • `/v1/users/:id`, `{id:int}`, trailing `/`
                              → rejected by schema._PATH_RE and the whole spec
                                 bounced to the next planning model for a
                                 shape the atlas extractors already fold.
  • same endpoint, two ids    → rejected outright; a duplicated treaty with a
                                 second consumer bounced the spec instead of
                                 being merged.

This module makes the persisted dict the canonical shape BEFORE validation:
one `endpoint` (method upper-cased, path normalized), `type` always present,
`boundary` kept only when it carries something beyond method/path (and then
synced), duplicates merged (first id wins, consumers unioned). Pure, total —
never raises on junk (a non-dict item is passed through for the validator to
name precisely).
"""
from __future__ import annotations

import re
from typing import Any

from observability.logging import get_logger
from v2.contracts.resolve import _cmp_key
from v2.contracts.schema import _HTTP_TYPES

_log = get_logger("squadcode.contracts.canon")

# `{id:int}` / `{id?}` / `{id:int?}` / `{id=5}` / `{id:guid}` → `{id}`; also a
# nested `{id{int}}` (legacy extractor shape) → `{id}`.
_CONSTRAINED_PARAM_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)(?:[:=?][^{}]*|\{[^{}]*\})\}+")
# Express / Rails / Go `:id` (optionally `:id?`) as a whole segment → `{id}`.
_COLON_PARAM_RE = re.compile(r"(?<=/):([A-Za-z_][A-Za-z0-9_]*)\??(?=/|$)")
# Django / Flask `<int:id>` / `<id>` as a whole segment → `{id}`.
_ANGLE_PARAM_RE = re.compile(r"(?<=/)<(?:[A-Za-z_][A-Za-z0-9_]*:)?([A-Za-z_][A-Za-z0-9_]*)>(?=/|$)")


def normalize_path(path: Any) -> str:
    """Fold the path shapes every extractor already folds into the schema's
    strict `{name}` template: `:id`→`{id}`, `{id:int}`→`{id}`, `<int:id>`→
    `{id}`, trailing slash stripped, leading slash ensured, whitespace
    trimmed. Case is PRESERVED (`/v1/filterCourses` stays). Empty stays
    empty so the validator still names it. Pure."""
    s = str(path or "").strip()
    if not s:
        return s
    s = _CONSTRAINED_PARAM_RE.sub(r"{\1}", s)
    if not s.startswith("/"):
        s = "/" + s
    s = _ANGLE_PARAM_RE.sub(r"{\1}", s)
    s = _COLON_PARAM_RE.sub(r"{\1}", s)
    if len(s) > 1 and s.endswith("/"):
        s = s.rstrip("/") or "/"
    return s


def _pick(*vals: Any) -> str:
    for v in vals:
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def canonicalize_contract(c: Any) -> Any:
    """One contract dict → canonical shape (a NEW dict; the input is not
    mutated). Non-dicts pass through untouched."""
    if not isinstance(c, dict):
        return c
    out = dict(c)
    ctype = _pick(out.get("type")) or "http_api"
    out["type"] = ctype
    if ctype not in _HTTP_TYPES:
        return out
    ep = out.get("endpoint") if isinstance(out.get("endpoint"), dict) else {}
    bd = out.get("boundary") if isinstance(out.get("boundary"), dict) else None
    # `boundary` is what Contract.from_dict trusted when present, so it wins
    # on a disagreement — but ONLY when it actually names a method/path (a
    # boundary carrying just `auth` must not blank a real endpoint to GET /).
    method = _pick((bd or {}).get("method"), ep.get("method")).upper()
    path = normalize_path(_pick((bd or {}).get("path"), ep.get("path")))
    out["endpoint"] = {**ep, "method": method, "path": path}
    if bd is not None:
        extra = {k: v for k, v in bd.items() if k not in ("method", "path")}
        if extra:
            out["boundary"] = {**bd, "method": method, "path": path}
        else:
            out.pop("boundary", None)   # redundant second source of truth
    return out


def endpoint_key(c: Any) -> tuple[str, str] | None:
    """(METHOD, folded path) identity of an HTTP-typed contract dict, or None
    when it has no usable endpoint (non-HTTP type / empty path)."""
    if not isinstance(c, dict) or str(c.get("type") or "http_api") not in _HTTP_TYPES:
        return None
    ep = c.get("endpoint") if isinstance(c.get("endpoint"), dict) else {}
    method = str(ep.get("method") or "").upper()
    path = str(ep.get("path") or "")
    if not method or not path:
        return None
    return (method, _cmp_key(path))


def _party_key(p: Any) -> str:
    if not isinstance(p, dict):
        return repr(p)
    return f"{p.get('project_id')}|{p.get('todo_idx')}|{p.get('todo_id')}"


def merge_duplicate_endpoints(contracts: list) -> tuple[list, list[dict]]:
    """Merge contracts that declare the SAME (method, folded path) under
    different ids: the FIRST keeps its id/producer/shapes, the later ones'
    consumers are unioned into it (deduped by party). Returns (merged list,
    merge records for the log). Non-dicts and endpoint-less contracts are
    kept in place. Pure."""
    kept: list = []
    by_key: dict[tuple[str, str], dict] = {}
    merges: list[dict] = []
    for c in contracts:
        key = endpoint_key(c)
        if key is None or key not in by_key:
            if key is not None:
                by_key[key] = c
            kept.append(c)
            continue
        first = by_key[key]
        seen = {_party_key(p) for p in (first.get("consumers") or []) if p is not None}
        merged_consumers = list(first.get("consumers") or [])
        for p in (c.get("consumers") or []):
            if _party_key(p) not in seen:
                seen.add(_party_key(p))
                merged_consumers.append(p)
        first["consumers"] = merged_consumers
        merges.append({"kept": first.get("id"), "dropped": c.get("id"),
                       "method": key[0], "path": key[1]})
    return kept, merges


def bind_party_projects(contracts: Any, todos: Any) -> tuple[list, dict]:
    """Fill an EMPTY party `project_id` from the party todo's own
    `edit_project_ids`, and DROP an http contract still unbindable after that.

    2026-09-06 live (`contract_route_lock_no_parties`, twice in 14 days with
    `party_keys=[{"prod": "", "cons": [""]}]`): the model emitted a contract
    whose parties carried `todo_idx` but no `project_id`. Nothing rejected it —
    `validate_contract` never required the field and `_party_serves_project`
    returns True for an empty id "never a false reject" — so the spec looked
    enforced while route_lock, producer_completeness, feedforward and the
    finalize verifier all bound NOBODY and silently no-opped.

    A todo that edits exactly ONE project names its party unambiguously, so
    infer it. A party whose todo edits several (or no) projects cannot be
    inferred: dropping the contract is honest (the finalize route-existence
    pass still covers the spec, forced by the degrade marker) where keeping it
    is theatre. Pure: never mutates the input contracts, never raises.

    Returns (contracts, report) with report = {"filled": n, "dropped": [ids],
    "reasons": [str]}."""
    from v2.contracts.rebind import todo_edit_ids  # noqa: PLC0415
    report: dict = {"filled": 0, "dropped": [], "reasons": []}
    items = contracts if isinstance(contracts, list) else []
    todo_list = todos if isinstance(todos, list) else []

    def _infer(party: Any) -> tuple[Any, str]:
        """(party, reason) — reason '' when the party is bound or was filled."""
        if not isinstance(party, dict):
            return party, "party is not an object"
        if str(party.get("project_id") or "").strip():
            return party, ""
        idx = party.get("todo_idx")
        if not isinstance(idx, int) or not (0 <= idx < len(todo_list)):
            return party, f"no project_id and todo_idx={idx!r} names no todo"
        ids = [str(i) for i in (todo_edit_ids(todo_list[idx]) or []) if i]
        uniq = list(dict.fromkeys(ids))
        if len(uniq) != 1:
            return party, (f"no project_id and todo_idx={idx} edits {uniq or 'no'} "
                           f"project(s) — cannot infer which one")
        report["filled"] += 1
        return {**party, "project_id": uniq[0]}, ""

    out: list = []
    for c in items:
        if not isinstance(c, dict):
            out.append(c)
            continue
        prod, why = _infer(c.get("producer"))
        reasons = [f"producer: {why}"] if why else []
        cons_out: list = []
        for j, cons in enumerate(c.get("consumers") or []):
            cp, cwhy = _infer(cons)
            if cwhy:
                reasons.append(f"consumers[{j}]: {cwhy}")
            cons_out.append(cp)
        if reasons and c.get("type", "http_api") in _HTTP_TYPES:
            cid = str(c.get("id") or "?")
            report["dropped"].append(cid)
            report["reasons"].append(f"{cid}: " + "; ".join(reasons))
            continue
        nc = dict(c)
        nc["producer"] = prod
        if c.get("consumers") is not None:
            nc["consumers"] = cons_out
        out.append(nc)
    if report["filled"] or report["dropped"]:
        _log.warning("contract_party_projects_bound", filled=report["filled"],
                     dropped=report["dropped"], reasons=report["reasons"][:3])
    return out, report


def canonicalize_contracts(contracts_raw: Any) -> Any:
    """The lock-on-validate entry: canonicalize every contract dict, then
    merge same-endpoint duplicates. Returns a new list (non-list input is
    returned as-is for the validator to reject)."""
    if not isinstance(contracts_raw, list):
        return contracts_raw
    canon = [canonicalize_contract(c) for c in contracts_raw]
    merged, merges = merge_duplicate_endpoints(canon)
    for m in merges:
        _log.info("contract_duplicate_merged", **m)
    return merged


def lock_validated(contracts_raw: Any) -> list[dict]:
    """Lock-on-validate (2026-06-11): a contract that passed
    validate_contracts + the todo_idx range checks IS a stable interface —
    flip `proposed`→`locked` so the execution-time gate
    (verifier.verify_contracts_locked) has something to honor. Never
    downgrades a terminal status (`deprecated`/`changed` stay — a deliberate
    non-buildable state). Non-dicts are dropped (validation already named
    them)."""
    out: list[dict] = []
    for c in (contracts_raw if isinstance(contracts_raw, list) else []):
        if not isinstance(c, dict):
            continue
        if str(c.get("status") or "proposed") == "proposed":
            c = {**c, "status": "locked"}
        out.append(c)
    return out


__all__ = [
    "bind_party_projects",
    "canonicalize_contract", "canonicalize_contracts", "endpoint_key",
    "lock_validated", "merge_duplicate_endpoints", "normalize_path",
]
