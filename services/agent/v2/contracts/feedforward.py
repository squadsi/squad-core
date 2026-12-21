"""Layer B — feed-forward contract reconcile (2026-07-21).

Root fix for cross-repo route drift (spec_43d3d7d6: backend built
`/account/authenticateao`, the two frontends called `/account/authenticate-otp`
and `/account/authenticatea-otp` — all shipped, all 404).

Why the old engine couldn't stop it: the "consumer sees the producer's merged
code" guarantee is INTRA-repo. Our real builds put the backend and each
frontend in SEPARATE repos with SEPARATE unmerged PRs — a consumer's workspace
never sees the producer's real route. The only cross-repo source of truth is
the contract, and the producer's REAL route was reconciled onto it only at
FINALIZE — after every consumer had already built against the (divergent)
proposal.

This module moves the reconcile EARLY: the instant a producer todo commits,
extract the route it ACTUALLY implemented (the same AST adapters the finalize
verifier uses), re-pin the contract endpoint to that reality, and write it
back into `session.data` so every DOWNSTREAM consumer todo — which the DAG
orders after the producer — reads the real route in its Phase-7 CONTRACTS
prompt block. Producer-reality reaches the consumers BEFORE they build.

Flag `contract_feedforward`, default OFF. Read-mostly, never raises, no LLM
call; worst case it no-ops and finalize behaves exactly as today.
"""
from __future__ import annotations

import json
from typing import Any, Optional

from observability.logging import get_logger
from v2.contracts import outcome as _outcome

_log = get_logger("squadcode.contract_feedforward")

# Same source-of-truth locations (and priority) the Phase-7 injector reads
# in spec_pipeline.py — (outer_key, list_key); outer=None ⇒ list at data root.
_CONTRACT_LOCATIONS: tuple[tuple[Optional[str], str], ...] = (
    ("spec", "contracts"),
    ("parsed_spec", "contracts"),
    (None, "contracts"),
)


def enabled(tenant_id: str = "") -> bool:
    """Live flag; default ON (kill switch). 2026-07-22: flipped ON — Layer B
    re-pins the contract to the producer's REAL built route and propagates it to
    downstream consumers before they build, so cross-repo parties plan against
    reality (the OTP class). Reads contracts durable-first. Never raises."""
    try:
        from flags import is_on
        return is_on("contract_feedforward", tenant_id=tenant_id or None, default=True)
    except Exception as e:
        _log.warning("contract_feedforward_flag_read_failed", error=str(e))
        return True


def _is_repin_candidate(url: str) -> bool:
    """A producer route a contract may be re-pinned to: at least one static
    segment, no unexpanded route token (`[controller]`, `{controller}`), no
    interpolation residue."""
    from v2.contracts.resolve import is_param_only_path  # noqa: PLC0415
    u = (url or "").strip()
    if not u or u == "/" or is_param_only_path(u):
        return False
    low = u.lower()
    return not any(t in low for t in ("[controller]", "[action]", "[area]",
                                      "{controller}", "{action}", "{area}", "${", "{{"))


def reconcile_endpoint(
    declared: tuple[str, str], prod_routes: set[tuple[str, str]],
) -> Optional[tuple[str, str]]:
    """Choose the producer's REAL (method, path) to re-pin the contract to.

    Mirrors the finalize verifier's reconcile heuristic EXACTLY (verifier.py
    ~403): the contract endpoint is the model's proposal, the built route is
    truth. Prefer a producer route on the SAME path (pure method drift); else
    adopt wholesale only when the producer implemented exactly ONE route.
    Ambiguous multi-route producers → None (never guess). Pure."""
    d_method = (declared[0] or "").upper()
    d_path = declared[1] or ""
    from v2.contracts.resolve import collapse_param_children  # noqa: PLC0415
    norm = collapse_param_children(
        {(m.upper(), u) for (m, u) in prod_routes if u and _is_repin_candidate(u)})
    if not norm or (d_method, d_path) in norm:
        return None
    # No drift when a built route AGREES with the declared one up to a dropped
    # controller prefix (2026-09-05 spec_d1e2435ae: the C# extractor lost
    # `[Route("api/NationalDayOffer")]` outside the hunk and this re-pinned the
    # contract to the truncated `/package/{packageId}` v2 — consumers then
    # planned against a path that 404s). Same rule the gates use.
    from v2.contracts.resolve import routes_agree  # noqa: PLC0415
    if any(routes_agree(d_method, d_path, m, u) for (m, u) in norm):
        return None
    same_path = [r for r in norm if r[1] == d_path]
    if len(same_path) == 1:
        return same_path[0]
    if len(norm) == 1:
        chosen = next(iter(norm))
        # A candidate with FEWER static segments than the declared path is a
        # prefix-LOST fact (`[HttpGet("current")]` with the class `[Route]`
        # outside the hunk → `/current`), not a shorter real route. Adopting
        # it wholesale re-pins the contract to a path that 404s and every
        # downstream consumer plans against it (2026-09-06 per-todo-gates
        # audit). Ambiguous → refuse, say so.
        from v2.contracts.scopes import static_segment_count  # noqa: PLC0415
        if static_segment_count(chosen[1]) < static_segment_count(d_path):
            _log.warning("contract_feedforward_ambiguous",
                         declared=f"{d_method} {d_path}", candidate=f"{chosen[0]} {chosen[1]}",
                         reason="candidate has fewer static segments than the declared path (prefix-lost fact)")
            return None
        # A lone route is adopted only when it is ABOUT the declared endpoint
        # (same rule as verifier._self_heal_target, audit D5 — 2026-09-06
        # refutation: a producer that registered only `GET /api/health`
        # alongside a service edit re-pinned EVERY contract it produces onto
        # the health route and told consumers to call it EXACTLY). "About"
        # = drift evidence, a prefix-tolerant path match, or a shared
        # RESOURCE segment (`/national-day-offer/current` → `/national-day-
        # offer/live` is the same resource under another action name).
        if not lone_route_is_about(declared, chosen):
            _log.info("contract_feedforward_lone_route_unrelated",
                      declared=f"{d_method} {d_path}", built=f"{chosen[0]} {chosen[1]}")
            return None
        return chosen
    return None


def lone_route_is_about(declared: tuple[str, str], built: tuple[str, str]) -> bool:
    """Is the producer's ONLY built route about the declared endpoint? True on
    drift evidence (`is_related_drift`), a prefix-tolerant path match
    (`paths_agree`), or a shared resource segment (`resources_overlap`). A
    bare infrastructure route (`/api/health`) or a route on another resource
    is not. Pure."""
    from v2.contracts.resolve import is_related_drift, paths_agree, resources_overlap  # noqa: PLC0415
    d_method, d_path = (declared[0] or "").upper(), declared[1] or ""
    m, u = built
    if is_related_drift((d_method, d_path), m, u) or paths_agree(u, d_path):
        return True
    return resources_overlap(d_path, u)


def _todo_identity(todo: dict, todo_result: dict,
                   todo_idx: Optional[int] = None,
                   ) -> "tuple[str, Optional[int], str]":
    """(project_id, todo_idx, todo_id) for the just-finished todo. project_id
    and the STABLE todo_id come from any milestone; todo_idx prefers the todo's
    authoring order_idx, then the caller's loop index, then a milestone. The
    stable todo_id (risk #5) survives reorder/split/merge/retry — party matching
    keys on it FIRST, falling back to idx only when it's absent."""
    pid, tid = "", ""
    for ms in (todo_result.get("milestones") or []):
        pid = ms.get("project_id") or pid
        tid = ms.get("todo_id") or tid
        if pid and tid:
            break
    # Prefer the AUTHORING index the contract parties key on: the todos row's
    # top-level `order_idx` COLUMN first (what create_todos_bulk wrote — the
    # 2026-09-06 audit found only the legacy `data.order_idx` was read, which
    # the hardened shape never carries, so every todo fell through to the
    # caller's loop index); then legacy data.order_idx; then the loop index;
    # then a milestone (often None here).
    tidx: Any = todo.get("order_idx")
    if tidx is None or isinstance(tidx, bool):
        tidx = (todo.get("data") or {}).get("order_idx")
    if tidx is None:
        tidx = todo_idx
    if tidx is None:
        for ms in (todo_result.get("milestones") or []):
            if ms.get("todo_idx") is not None:
                tidx = ms.get("todo_idx")
                break
    return pid, (int(tidx) if isinstance(tidx, int) else None), str(tid or "")


def _collect_diff(todo_result: dict) -> dict[str, str]:
    """Merge every milestone's per-file diff into one {file: difftext} map."""
    out: dict[str, str] = {}
    for ms in (todo_result.get("milestones") or []):
        dpf = ms.get("diff_per_file") or {}
        if isinstance(dpf, dict):
            for k, v in dpf.items():
                out[str(k)] = str(v)
    return out


def _session_data(session: dict) -> dict:
    data = session.get("data") or {}
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (ValueError, TypeError) as e:
            _log.debug("contract_feedforward_data_parse_failed", error=str(e))
            data = {}
    return data if isinstance(data, dict) else {}


def _load_contracts(session: dict) -> tuple[list, Optional[tuple[Optional[str], str]]]:
    """First populated contract list + the location it came from (so we can
    persist back to the SAME place). ([], None) when none is populated."""
    data = _session_data(session)
    for outer, key in _CONTRACT_LOCATIONS:
        container = data if outer is None else data.get(outer)
        if isinstance(container, dict):
            lst = container.get(key)
            if isinstance(lst, list) and lst:
                return lst, (outer, key)
    return [], None


def load_contracts_durable(session: dict, spec: Optional[dict] = None):
    """DURABLE-FIRST contract load — mirrors the finalize gate (the
    `specs.contracts` column survives session expiry; `session.data` is the
    in-flight fallback). 2026-07-22 incident: route_lock/feedforward read ONLY
    session.data and found nothing (the contracts live in the DB column), so
    they silently no-op'd while the finalize gate — which reads durable-first —
    DID run. Returns (contracts, location); location `("durable","contracts")`
    means it came from the DB row (persist re-pins via update_spec)."""
    spec_id = ((spec or {}).get("id") or (session or {}).get("spec_id") or "").strip()
    if spec_id:
        try:
            from v2.spec import get_spec  # noqa: PLC0415
            row = get_spec(spec_id) or {}
            c = row.get("contracts")
            if isinstance(c, list) and c:
                return c, ("durable", "contracts")
        except Exception as e:
            _log.warning("contract_durable_load_failed", spec_id=spec_id[:12], error=str(e))
    return _load_contracts(session)


def _party_matches(party: dict, pid: str, tidx: Optional[int], tid: str = "") -> bool:
    """A contract party matches the current todo when their STABLE todo_id
    agrees (risk #5 — reorder/split-safe), else by (project_id, todo_idx). The
    id path only fires when BOTH sides carry a non-empty todo_id."""
    if not isinstance(party, dict):
        return False
    p_tid = str(party.get("todo_id") or "")
    if tid and p_tid:
        return p_tid == tid
    return (tidx is not None
            and party_todo_idx(party) == tidx
            and (party.get("project_id") or "") == pid)


def party_todo_idx(party: dict) -> Optional[int]:
    """A party's `todo_idx` as an INT, or None when it names no position.

    The model may emit `"todo_idx": "0"` and a JSON round-trip keeps it a
    string, so the raw-dict comparison `party["todo_idx"] == tidx` was False for
    every todo — the party bound NOBODY and every todo-scoped layer (LAW,
    route_lock, producer_completeness, lock_semantics, feedforward) silently
    no-opped on a spec that looked enforced (2026-09-07 hunt). `Contract.
    from_dict` already coerces; the raw path did not."""
    raw = (party or {}).get("todo_idx") if isinstance(party, dict) else None
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return raw
    text = str(raw).strip()
    return int(text) if text.lstrip("-").isdigit() else None


def _is_producer(contract: dict, pid: str, tidx: Optional[int], tid: str = "") -> bool:
    if not isinstance(contract, dict):
        return False
    return _party_matches(contract.get("producer") or {}, pid, tidx, tid)


def _persist(session: dict, spec: dict, location: tuple[Optional[str], str],
             contracts: list) -> None:
    """Write the re-pinned list back to session.data at the SAME location.
    In-memory is already fresh (we mutated the dicts in place); this covers a
    downstream todo that reloads the session from the DB. Best-effort."""
    outer, key = location
    try:
        # Durable source → persist to the specs.contracts column (the same
        # place the finalize gate reads + reconciles), not session.data.
        if outer == "durable":
            spec_id = ((spec or {}).get("id") or "").strip()
            if spec_id:
                from v2.spec import update_spec  # noqa: PLC0415
                update_spec(spec_id, contracts=contracts)
            return
        from v2.orchestration import session_manager  # noqa: PLC0415
        sid = session.get("id") or (spec or {}).get("session_id") or ""
        if not sid:
            return
        payload: dict[str, Any] = {key: contracts} if outer is None else {outer: {key: contracts}}
        session_manager.update(sid, data=payload)
    except Exception as e:
        _log.warning("contract_feedforward_persist_failed", error=str(e))


def reconcile_after_producer(
    *, session: dict, spec: dict, todo: dict, todo_result: dict, projects: dict,
    todo_idx: Optional[int] = None,
) -> Optional[dict]:
    """Entry point, called from `_after_todo_pipeline_result_v2` right after a
    todo finishes OK. If the todo is a contract PRODUCER and its built route
    differs from the contract's proposal, re-pin the contract (endpoint +
    honest note) so downstream consumers plan against reality. Evaluated PER
    PROJECT SCOPE (2026-09-06). Returns a summary dict when it reconciled
    anything, else None. Never raises."""
    try:
        _sid = str((spec or {}).get("id", ""))[:16]
        if not todo_result.get("ok"):
            _outcome.record("feedforward", "todo_not_ok", spec_id=_sid, todo_idx=todo_idx)
            return None
        tenant = (session.get("tenant_id") or "") if isinstance(session, dict) else ""
        if not enabled(tenant):
            _log.warning("contract_feedforward_disabled", tenant=tenant[:16])
            _outcome.record("feedforward", "disabled", spec_id=_sid, todo_idx=todo_idx)
            return None
        contracts, location = load_contracts_durable(session, spec)
        if not contracts:
            _outcome.record("feedforward", "no_contracts", spec_id=_sid, todo_idx=todo_idx)
            return None
        pid, tidx, tid = _todo_identity(todo, todo_result, todo_idx=todo_idx)
        from v2.contracts.schema import is_ungrounded  # noqa: PLC0415
        from v2.contracts.scopes import party_in_scope, project_scopes  # noqa: PLC0415
        scopes = project_scopes(todo_result, fallback_pid=pid)
        pids = [p for p, _ in scopes] or [pid]
        multi = len(pids) > 1
        producers_by_pid = {
            p: [c for c in contracts if isinstance(c, dict) and not is_ungrounded(c)
                and party_in_scope(c.get("producer") or {}, p, tidx, tid, multi)]
            for p in pids
        }
        if not any(producers_by_pid.values()):
            _outcome.record("feedforward", "no_parties", spec_id=_sid, pid=pid, tidx=tidx)
            return None
        if not scopes:
            _outcome.record("feedforward", "no_diff", spec_id=_sid, pid=pid, tidx=tidx)
            return None
        from v2.contracts import lock_semantics as _lock  # noqa: PLC0415
        from v2.contracts.registry import (  # noqa: PLC0415
            producer_facts_for_diff,
        )
        reconciled: list[dict] = []
        saw_facts = False
        for pid_s, diff in scopes:
            producer_contracts = producers_by_pid.get(pid_s) or []
            if not producer_contracts:
                continue
            facts = producer_facts_for_diff(diff, (projects or {}).get(pid_s) or {})
            if not facts:
                _log.info("contract_feedforward_no_producer_facts",
                          pid=pid_s, files=list(diff.keys())[:5])
                continue
            # A root/param-only/token fact names no route — never a re-pin target
            # (2026-09-06 audit: `[HttpGet]` with the class route outside the hunk
            # re-pinned a contract to `/`).
            prod_routes = {(f.method.upper(), f.url) for f in facts
                           if getattr(f, "method", "") and _is_repin_candidate(f.url)}
            if not prod_routes:
                continue
            saw_facts = True
            _movable = _unambiguous_repins(producer_contracts, prod_routes)
            _taken = _taken_endpoints(contracts, _movable)
            for c in _movable:
                r = _repin_one(c, prod_routes, tenant, _taken)
                if r:
                    reconciled.append(r)
        if not saw_facts:
            _outcome.record("feedforward", "no_facts", spec_id=_sid, pid=pid, scopes=pids)
            return None
        if not reconciled:
            _outcome.record("feedforward", "ok", spec_id=_sid, pid=pid, scopes=pids)
            return None
        _persist(session, spec, location or (None, "contracts"), contracts)
        _log.info(
            "contract_feedforward_reconciled",
            spec_id=_sid,
            producer_pid=pid, count=len(reconciled),
            routes=[r["to"] for r in reconciled],
        )
        _outcome.record("feedforward", "reconciled", spec_id=_sid, pid=pid,
                        contracts=[r["contract_id"] for r in reconciled])
        return {"reconciled": reconciled}
    except Exception as e:
        _log.warning("contract_feedforward_failed", error=str(e))
        _outcome.record("feedforward", "error", err=type(e).__name__)
        return None


def _unambiguous_repins(producer_contracts: list, prod_routes: set) -> list:
    """The producer contracts whose re-pin target is theirs ALONE. One built
    route cannot be the implementation of TWO contracts: when a todo that
    produces several contracts built a single route, re-pinning every contract
    onto it (the 2026-09-06 health-route refutation) is wrong for all but at
    most one of them — and we cannot tell which, so none is re-pinned. Pure."""
    targets: dict = {}
    for c in producer_contracts:
        ep = c.get("endpoint") if isinstance(c, dict) else None
        if not isinstance(ep, dict):
            continue
        chosen = reconcile_endpoint(((ep.get("method") or "GET"), (ep.get("path") or "/")), prod_routes)
        if chosen:
            targets.setdefault(chosen, []).append(c)
    out = []
    for chosen, cs in targets.items():
        if len(cs) > 1:
            _log.warning("contract_feedforward_shared_target_refused",
                         built=f"{chosen[0]} {chosen[1]}", contracts=[c.get("id") for c in cs])
            continue
        out.append(cs[0])
    return out


def _taken_endpoints(all_contracts, moving) -> set:
    """The (METHOD, path) every OTHER contract already declares. Re-pinning onto
    one of them makes two contracts share an endpoint — a shape
    `schema.validate_contracts` rejects outright, and the pair then fight over
    the same route forever (2026-09-07 hunt)."""
    moving_ids = {id(c) for c in (moving or [])}
    out = set()
    for c in (all_contracts or []):
        if not isinstance(c, dict) or id(c) in moving_ids:
            continue
        ep = c.get("endpoint")
        if isinstance(ep, dict) and ep.get("path"):
            out.add(((ep.get("method") or "GET").upper(), ep.get("path")))
    return out


def _repin_one(c: dict, prod_routes: set, tenant: str, taken: set | None = None) -> Optional[dict]:
    """Re-pin ONE producer contract to its built route (in place). None when
    nothing to do or the hybrid lock forbids it."""
    from v2.contracts import lock_semantics as _lock  # noqa: PLC0415
    ep = c.get("endpoint")
    if not isinstance(ep, dict):
        return None
    declared = ((ep.get("method") or "GET"), (ep.get("path") or "/"))
    chosen = reconcile_endpoint(declared, prod_routes)
    if not chosen:
        return None
    if (chosen[0].upper(), chosen[1]) in (taken or set()):
        _log.warning("contract_feedforward_target_belongs_to_another_contract",
                     contract=c.get("id"), built=f"{chosen[0]} {chosen[1]}")
        return None
    # Hybrid lock (2026-08-15): once a consumer has committed against
    # this contract it is IMMUTABLE — the producer must re-build to the
    # contract, not drag the contract to the producer. In strict, skip
    # the re-pin (the divergence becomes a CONTRACT_VIOLATION at Gate 4);
    # in shadow, proceed but log the would-block.
    if not _lock.reconcile_allowed(c, tenant):
        return None
    # `ANY` is a WILDCARD fact (Django urlpatterns, Go net/http), not a verb a
    # contract may declare: adopt the built PATH and keep the declared method
    # (2026-09-06 skeptic — a contract re-pinned to "ANY /x" tells consumers to
    # call a method that does not exist).
    from v2.contracts.resolve import ANY_METHOD  # noqa: PLC0415
    chosen = (declared[0], chosen[1]) if chosen[0] == ANY_METHOD else chosen
    if (chosen[0], chosen[1]) == (declared[0], declared[1]):
        return None
    ep["method"], ep["path"] = chosen[0], chosen[1]
    note = (
        f"PRODUCER ALREADY IMPLEMENTED THIS AT {chosen[0]} {chosen[1]} — "
        f"consumers MUST call EXACTLY this method + path (verified from "
        f"the producer's committed code, not a proposal)."
    )
    _to = {"method": chosen[0], "path": chosen[1]}
    # Pre-lock relock is EXPLICIT/versioned, not a silent heal. Guarded so
    # a non-int model-authored version can't abort the reconcile
    # mid-mutation.
    try:
        c["version"] = int(c.get("version") or 1) + 1
        note += f" [relock v{c['version']}]"
        _to["version"] = c["version"]
    except Exception as _ve:  # noqa: BLE001
        _log.debug("contract_relock_version_skip", err=type(_ve).__name__)
    c["notes"] = ((c.get("notes") or "") + "\n" + note).strip()
    return {
        "contract_id": c.get("id"),
        "from": {"method": declared[0], "path": declared[1]},
        "to": _to,
    }
