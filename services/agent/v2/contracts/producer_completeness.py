"""v2/contracts/producer_completeness.py — FORCE the producer to build the endpoint.

The exact gap behind spec_d70647e5 (backend built 0 of 6 promised endpoints, shipped
`completed`): `route_lock.check_party` returns None when the producer emitted NOTHING
(comment at route_lock.py:~112: "None when… the party emitted nothing"). It enforces
route DRIFT (built the wrong path) but deliberately SKIPS "built nothing for a
required producer contract" — the worst case. The contract-injection prompt TELLS
the producer to build the endpoint, but nothing FORCES a re-do when it doesn't.

This closes that gap: for a PRODUCER todo whose diff is non-empty, if the contract's
canonical endpoint is NOT among the routes it actually built → flag it → the caller
flips the todo to an internal re-do with a hard "you did NOT build METHOD /path —
build it now" directive. Reuses route_lock's contract loading + adapter extraction
(no new detection logic). Bounded by the same re-do budget. Never raises.

Enforced DIRECTLY (no flag, no shadow) per the no-flags-during-core rule. The
false-positive surfaces are contained IN CODE (fable review 2026-08-15):
  - ok-guard: a todo that already FAILED is never scanned (its real error would be
    overwritten).
  - empty-diff + no_diff (legit NO_CHANGES, endpoint may pre-exist) → skip, logged.
  - adapter=None (unsupported language) → LOUD skip, never blind-flag every producer.
  - adapters_for_files (plural) → a multi-language diff extracts BOTH sides.
  - re-do budget (attempt_no ≤ _MAX_REDOS) → a framework-forced miss never loops.
Residual FPs to keep tightening in real runs (bounded by the re-do budget):
  (a) a producer todo_idx spec-gen bound wrong (endpoint built in ANOTHER todo);
  (b) FIXED 2026-10-01 (spec_58a6b9aa, Example/Aya diploma-cert empty-emails): an
      endpoint that pre-exists and the todo edited only its handler BODY (route
      decl outside the diff hunks). The diff-only `_built()` saw no new route
      signature and flagged `CONTRACT_PRODUCER_MISSING` 3× on a legit logic fix.
      `_route_exists_in_repo` now consults the producer repo (atlas
      `producer_routes_for` → `intent.exact_producer_route_exists`) BEFORE
      flagging: a route that verifiably already exists is NOT producer-missing.
      Because suppression is a SAFETY decision, it is matched NO WEAKER than
      `_built` (fable FN review 2026-10-01): rows are FRESHNESS-stamped via
      `route_existence.route_fresh` (a stale ghost of a deleted route no longer
      counts — spec_d70647e5 class), and matched with `require_method=True` so a
      `GET /x` row never suppresses a `POST /x` contract and a list route never
      suppresses an item route. FAIL-SAFE — any lookup miss / stale / cold atlas
      falls back to flagging. Flag-gated (producer-exists-guard /
      `producer_exists_guard`, default ON).
The pure comparison is unit-tested.
"""
from __future__ import annotations

from typing import Optional

from observability.logging import get_logger
from v2.contracts import outcome as _outcome

_log = get_logger("squadcode.contracts.producer_completeness")

# Same re-do budget as route_lock — a framework-forced miss must not loop forever.
_MAX_REDOS = 2


def _exists_guard_on(tenant_id: str) -> bool:
    """Whether the repo-existence guard runs before flagging producer-missing.
    Default ON, reversible. is a hard operator
    override (off/false/0/no → off; on/true/1/yes → on); otherwise the
    `producer_exists_guard` flag, default True. Never raises (→ guard on)."""
    try:
        from flags import is_on  # noqa: PLC0415
        return is_on("producer_exists_guard", tenant_id=tenant_id or None, default=True)
    except Exception as e:  # noqa: BLE001
        _log.debug("producer_exists_guard_flag_read_failed", err=type(e).__name__)
        return True


def _project_for_pid(pid: str, projects: dict) -> Optional[dict]:
    """The project record for `pid` (dict keyed by id, or any value whose id
    matches). None when absent — the caller then cannot verify existence and
    FALLS BACK to flagging (fail-safe toward the gate)."""
    if not pid or not isinstance(projects, dict):
        return None
    p = projects.get(pid)
    if isinstance(p, dict):
        return p
    for v in projects.values():
        if isinstance(v, dict) and str(v.get("id") or "") == str(pid):
            return v
    return None


def _route_exists_in_repo(canonical: tuple, pid: str, projects: dict,
                          tenant_id: str) -> bool:
    """True ONLY when the producer project `pid` VERIFIABLY already SERVES the
    canonical (method, path) in the repo (atlas `kind='endpoint'` nodes), matched
    at least as strictly as `_built`: a FRESH row whose METHOD AGREES and whose
    param-inclusive PATH shape matches. A modify-existing-endpoint spec changes the
    handler BODY of a route whose declaration sits OUTSIDE the diff hunk
    (spec_58a6b9aa: the diploma-certificate report route already existed in v1API's
    ReportsController.cs; the fix joined user→email, adding NO new route signature)
    — the diff-only `_built()` can't see it, so without this the gate falsely flags
    producer-missing and burns redos.

    SUPPRESSION IS A SAFETY DECISION, so it must be NO WEAKER than `_built`
    (2026-10-01, fable FN-A/FN-B/FN-param):
      - FRESHNESS (P1-A): `producer_routes_for` rows carry `indexed_at` but no
        `fresh` key, so the matcher's `fresh is False` skip was a no-op and a
        DELETED/RENAMED route's STALE ghost row counted as "exists" → suppressed a
        real gap (spec_d70647e5 class). We STAMP `fresh` with the SAME helper the
        sibling callers use (`route_existence.route_fresh`) — a stale/undateable
        row → not fresh → NOT trusted → the gate STILL FLAGS (fail-safe).
      - METHOD + SHAPE (P1-B/P2): `exact_producer_route_exists` is verb-agnostic
        for grounding, so a `POST /x` contract was suppressed by an existing
        `GET /x` (ships a 405 with no downstream net). We pass `require_method=True`
        so suppression requires the row's method to AGREE (shared `routes_agree`
        rule) AND its list/item param shape to match.

    FAIL-SAFE: any lookup failure / unknown project / empty or stale atlas →
    returns False → the gate still flags (never silently passes a real gap).
    Never raises."""
    try:
        import time  # noqa: PLC0415
        cm, cp = canonical
        if not cp:
            return False
        proj = _project_for_pid(pid, projects)
        wid = str((proj or {}).get("workspace_id") or "")
        if not (tenant_id and wid and pid):
            return False
        from atlas.db import producer_routes_for  # noqa: PLC0415
        from v2.contracts.intent import exact_producer_route_exists  # noqa: PLC0415
        from v2.contracts.route_existence import route_fresh  # noqa: PLC0415
        rows = list(producer_routes_for(
            tenant_id, workspace_id=wid, project_id=str(pid)) or [])
        if not rows:
            return False
        # P1-A: stamp freshness so the matcher's `fresh is False` skip is active —
        # a stale/undateable ghost row must NOT be trusted as evidence of presence.
        now = time.time()
        rows = [{**r, "fresh": route_fresh(r, now_ts=now)}
                for r in rows if isinstance(r, dict)]
        # P1-B/P2: method-equal + param-shape suppression (as strict as `_built`).
        return exact_producer_route_exists(cp, rows, method=cm, require_method=True)
    except Exception as e:  # noqa: BLE001
        _log.warning("producer_exists_guard_lookup_failed", err=type(e).__name__,
                     pid=str(pid or "")[:16])
        return False


def _built(canonical: tuple, facts: list) -> bool:
    """True if any emitted producer route agrees with the canonical (method,path)."""
    from v2.contracts.resolve import is_param_only_path  # noqa: PLC0415
    from v2.contracts.route_lock import _routes_agree
    cm, cp = canonical
    for f in facts or []:
        m = getattr(f, "method", "")
        u = getattr(f, "url", "")
        if is_param_only_path(u):
            continue   # `/{id}` / `/` names no route → proves nothing built
        if m and _routes_agree(cm, cp, m, u):
            return True
    return False


def verb_unverified_matches(canonical: tuple, facts: list) -> list[str]:
    """The routes that "built" `canonical` ONLY through an unchecked verb —
    an `ANY` fact from a registration site that names no HTTP method (a Django
    urlconf row, a net/http `HandleFunc`) whose view/handler is not in the
    diff. [] when a real, verb-checked route matched.

    2026-09-06 audit2/verbs (merge critic S-2): a producer that committed only
    `path('api/items/<int:id>/', views.item_detail)` for a `DELETE
    /api/items/{id}` contract passed route_lock, verify_producer AND this gate
    even when the view served GET — the verb was never looked at. Without the
    workspace the view cannot be read, so this stays an ADVISORY (never a
    re-do): the pass is real, its blindness is now on the record."""
    from v2.contracts.resolve import is_param_only_path  # noqa: PLC0415
    from v2.contracts.route_lock import _routes_agree
    cm, cp = canonical
    hits: list[str] = []
    for f in facts or []:
        m, u = getattr(f, "method", ""), getattr(f, "url", "")
        if not m or is_param_only_path(u) or not _routes_agree(cm, cp, m, u):
            continue
        if (m or "").upper() == "ANY" and getattr(f, "verb_unverified", False):
            hits.append(f"{m.upper()} {u}")
        else:
            return []          # a verb-checked route really built it
    return sorted(set(hits))


def _producer_facts(diff: dict) -> tuple[list, bool]:
    """Extract producer routes across EVERY language in the diff (plural adapters
    so a multi-language diff never drops a side). Returns (facts, had_adapter);
    had_adapter is False when NO file maps to a known adapter (unsupported
    language → caller treats it as 'cannot tell', not 'built nothing')."""
    from v2.contracts.registry import adapters_for_files
    facts: list = []
    groups = adapters_for_files(diff.keys())
    for adapter, files in groups:
        sub = {k: diff[k] for k in files if k in diff}
        try:
            facts.extend(adapter.extract_producer_facts(sub) or [])
        except Exception as e:  # noqa: BLE001
            _log.debug("producer_completeness_extract_failed", err=type(e).__name__)
    return facts, bool(groups)


def find_missing_producer_endpoints(*, session: dict, todo: dict,
                                    todo_result: dict, projects: dict,
                                    spec: Optional[dict] = None,
                                    todo_idx: Optional[int] = None,
                                    tenant_id: str = "") -> list[dict]:
    """Contract endpoints THIS producer todo OWNS but did NOT build. Each:
    {contract_id, method, path, built:[routes]}. Reuses route_lock. Never raises.

    Skips the false-positive shapes (empty diff + no_diff, no adapter) so shadow
    telemetry measures only genuine misses."""
    try:
        from v2.contracts import route_lock as _rl
        _sid = str((spec or {}).get("id", ""))[:16]
        contracts, _loc = _rl.load_contracts_durable(session, spec)
        if not contracts:
            _outcome.record("producer_completeness", "no_contracts", spec_id=_sid, todo_idx=todo_idx)
            return []
        pid, tidx, tid = _rl._todo_identity(todo, todo_result, todo_idx=todo_idx)
        if tidx is None and not tid:
            _outcome.record("producer_completeness", "no_todo_idx", spec_id=_sid, pid=pid)
            return []
        from v2.contracts.schema import is_ungrounded  # noqa: PLC0415
        from v2.contracts.scopes import project_scopes, role_in_scope  # noqa: PLC0415
        # PER PROJECT SCOPE, exactly like route_lock (2026-09-06 hunt, found by
        # two independent lenses): this gate judged ONE merged diff under ONE
        # `pid`, so on a multi-project todo result a route built in project B
        # satisfied project A's contract ("the producer built it" when it did
        # not), and which contracts bound at all depended on milestone order.
        scopes = project_scopes(todo_result, fallback_pid=pid)
        producers_by_pid = {
            p: [c for c in contracts if isinstance(c, dict) and not is_ungrounded(c)
                and role_in_scope(c, p, tidx, tid, len(scopes) > 1) == "producer"]
            for p, _ in scopes
        }
        producers = [c for cs in producers_by_pid.values() for c in cs]
        if not producers:
            _outcome.record("producer_completeness", "no_parties", spec_id=_sid, pid=pid, tidx=tidx)
            return []
        diff = _rl._collect_diff(todo_result)
        # Empty diff: either the endpoint pre-exists and the executor legitimately
        # made NO_CHANGES (a success shape), or it genuinely built nothing. We
        # cannot tell the two apart without a repo lookup, so we DON'T force a
        # re-do on an empty diff — flag only when the todo wrote code that omits
        # the route. (spec_d70647e5's producer wrote OTHER code, so a non-empty
        # diff still catches it.)
        if not diff:
            _log.info("producer_completeness_empty_diff_skip", pid=pid,
                      no_diff=bool(todo_result.get("no_diff")),
                      producers=[c.get("id") for c in producers])
            _outcome.record("producer_completeness", "no_diff", spec_id=_sid, pid=pid,
                            no_diff=bool(todo_result.get("no_diff")))
            return []
        prod_facts, had_adapter = _producer_facts(diff)
        if not had_adapter:
            # No recognized language in the diff → cannot enforce; LOUD skip like
            # route_lock rather than blind-flag every producer (unsupported lang).
            _log.warning("producer_completeness_no_adapter", pid=pid,
                         files=list(diff.keys())[:5],
                         producers=[c.get("id") for c in producers])
            _outcome.record("producer_completeness", "no_adapter", spec_id=_sid, pid=pid,
                            files=list(diff.keys())[:5])
            return []
        guard_on = _exists_guard_on(tenant_id)
        out: list[dict] = []
        for pid_s, scope_diff in scopes:
            scope_producers = producers_by_pid.get(pid_s) or []
            if not scope_producers:
                continue
            scope_facts, scope_adapter = (
                (prod_facts, had_adapter) if len(scopes) == 1
                else _producer_facts(scope_diff))
            if not scope_adapter:
                _log.warning("producer_completeness_no_adapter", pid=pid_s,
                             files=list((scope_diff or {}).keys())[:5],
                             producers=[c.get("id") for c in scope_producers])
                continue
            out.extend(_judge_scope(scope_producers, scope_facts, _sid, pid_s,
                                    todo_idx, projects=projects,
                                    tenant_id=tenant_id, guard_on=guard_on))
        if not out:
            _outcome.record("producer_completeness", "ok", spec_id=_sid, pid=pid, tidx=tidx)
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("producer_completeness_scan_failed", err=type(e).__name__)
        _outcome.record("producer_completeness", "error", err=type(e).__name__)
        return []


def _judge_scope(producers: list, prod_facts: list, spec_id: str, pid: str,
                 todo_idx, projects: Optional[dict] = None,
                 tenant_id: str = "", guard_on: bool = True) -> list[dict]:
    """The missing-producer rows for ONE project scope. A contract is judged
    ONLY against the facts of its own project's diff."""
    out: list[dict] = []
    for c in producers:
        canonical = _rl_canonical(c)
        if canonical is None:
            continue
        if _built(canonical, prod_facts):
            blind = verb_unverified_matches(canonical, prod_facts)
            if blind:
                # Advisory only — the endpoint IS registered; what nothing
                # checked is the METHOD (audit2/verbs, critic S-2).
                _log.warning("producer_completeness_verb_unverified",
                             spec_id=spec_id, pid=pid, todo_idx=todo_idx,
                             contract_id=c.get("id"),
                             canonical=f"{canonical[0]} {canonical[1]}",
                             matched=blind[:5])
                _outcome.record("producer_completeness", "verb_unverified",
                                spec_id=spec_id, pid=pid, todo_idx=todo_idx,
                                contract=c.get("id"))
            continue
        # Repo-existence guard (spec_58a6b9aa): the diff built no NEW route
        # signature for `canonical`, but the route may ALREADY EXIST in the
        # producer repo and this spec only MODIFIED its handler body. A route
        # that verifiably exists on disk/atlas is NOT producer-missing — the
        # producer exists. FAIL-SAFE: _route_exists_in_repo returns False on any
        # lookup failure / cold atlas, so a GENUINE gap still flags.
        if guard_on and _route_exists_in_repo(canonical, pid, projects or {},
                                              tenant_id):
            _log.info("producer_completeness_route_preexists",
                      spec_id=spec_id, pid=pid, todo_idx=todo_idx,
                      contract_id=c.get("id"),
                      canonical=f"{canonical[0]} {canonical[1]}")
            _outcome.record("producer_completeness", "route_preexists",
                            spec_id=spec_id, pid=pid, todo_idx=todo_idx,
                            contract=c.get("id"))
            continue
        out.append({
            "contract_id": c.get("id"), "method": canonical[0], "path": canonical[1],
            "built": sorted(f"{(f.method or '').upper()} {f.url}"
                            for f in prod_facts if getattr(f, "method", "")),
        })
    return out


def _rl_canonical(c):
    from v2.contracts import route_lock as _rl  # noqa: PLC0415
    return _rl._canonical(c)


def redo_directive(missing: list[dict]) -> str:
    """The hard re-do directive: build the missing producer endpoint(s) now."""
    lines = [
        "CONTRACT_PRODUCER_MISSING — you are the PRODUCER for the endpoint(s) "
        "below, but your changes do NOT implement them. A todo in ANOTHER repo "
        "WILL call each one — if you don't build it, the whole feature ships a UI "
        "wired to a route that doesn't exist. Build each now, at the EXACT method "
        "+ path, returning the contract's declared shape:",
    ]
    for m in missing:
        tail = (f"  (you built: {', '.join(m['built'])})" if m.get("built")
                else "  (you built NOTHING for it)")
        lines.append(f"- BUILD: {m['method']} {m['path']}  "
                     f"(contract `{m['contract_id']}`){tail}")
    lines.append("Add the route + controller/handler for each. This is verified "
                 "again after you commit — do not skip any.")
    return "\n".join(lines)


def enforce(*, session: dict, todo: dict, todo_result: dict, projects: dict,
            spec: Optional[dict] = None, todo_idx: Optional[int] = None,
            attempt_no: int = 1, tenant_id: str = "") -> Optional[str]:
    """Binding entry for _enforce_contracts_after_todo. Returns a re-do directive
    when a producer endpoint is missing — the contract is enforced DIRECTLY (no
    flag, no shadow). Guards: a not-ok todo is never scanned (its real error
    stays); past the re-do budget (_MAX_REDOS) it stops forcing so a framework-
    forced miss can't loop. Never raises."""
    try:
        # ok-guard: a todo that already failed keeps its real error — never let a
        # crash's empty diff read as "producer built nothing" and overwrite the
        # failure cause (SISA classifies on it).
        _sid = str((spec or {}).get("id", ""))[:16] if isinstance(spec, dict) else ""
        if not todo_result.get("ok"):
            _outcome.record("producer_completeness", "todo_not_ok", spec_id=_sid, todo_idx=todo_idx)
            return None
        if int(attempt_no or 1) > _MAX_REDOS:
            _outcome.record("producer_completeness", "budget_exhausted", spec_id=_sid,
                            todo_idx=todo_idx, attempt_no=attempt_no)
            return None
        missing = find_missing_producer_endpoints(
            session=session, todo=todo, todo_result=todo_result,
            projects=projects, spec=spec, todo_idx=todo_idx,
            tenant_id=tenant_id)
        if not missing:
            return None
        _outcome.record("producer_completeness", "redo", spec_id=_sid, todo_idx=todo_idx,
                        attempt_no=attempt_no, contracts=[m.get("contract_id") for m in missing])
        _log.info(
            "producer_completeness_redo",
            spec_id=(spec or {}).get("id") if isinstance(spec, dict) else None,
            todo_idx=todo_idx, attempt_no=attempt_no,
            contract_ids=[m.get("contract_id") for m in missing],
            missing=[f"{m.get('method')} {m.get('path')}" for m in missing])
        return redo_directive(missing)
    except Exception as e:  # noqa: BLE001
        _log.warning("producer_completeness_enforce_skipped", err=type(e).__name__)
        _outcome.record("producer_completeness", "error", err=type(e).__name__)
        return None


__all__ = ["find_missing_producer_endpoints", "redo_directive", "enforce",
           "verb_unverified_matches"]
