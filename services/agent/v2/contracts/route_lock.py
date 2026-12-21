"""Layer A — binding route lock (2026-07-21).

The spec_43d3d7d6 proof: the contract was created first, concrete, and
`locked` (path `/account/authenticatea-otp`). newpanel emitted it verbatim;
the backend wrote `authenticateao` and Panel wrote `authenticate-otp`. Three
independent LLM agents each turned the contract's route — injected as PROSE —
into their own string. One obeyed, two didn't. "Created first" ≠ "binding".

Layer A makes the contract route BINDING: after a todo commits, compare the
route it ACTUALLY emitted (the AST adapters that already extract it) to the
contract's canonical route. A party that used a different string is flipped
to an INTERNAL RE-DO with an exact-literal corrective directive (block =
internal re-do, never a customer error) — so all parties converge on ONE
route before any PR opens.

Bounded: forces at most `_MAX_REDOS` re-dos per todo. If a producer genuinely
cannot emit the contract route (framework collision) it stops after the
budget and hands off to Layer B (feed-forward makes the producer's real route
the new canonical for consumers) — never an infinite loop, never a zombie.

Flag `contract_route_lock`, default OFF (kill switch). Deterministic, no LLM
call, never raises.
"""
from __future__ import annotations

from typing import Optional

from observability.logging import get_logger
from v2.contracts import outcome as _outcome
from v2.contracts.feedforward import (  # noqa: F401 — re-exported: producer_completeness / spec_pipeline read them off this module
    _collect_diff,
    _is_producer,
    _party_matches,
    _todo_identity,
    load_contracts_durable,
)
from v2.contracts.resolve import (
    _cmp_key,
    is_param_only_path,
    is_related_drift,
    routes_agree,
)
from v2.contracts.scopes import project_scopes, role_in_scope

_log = get_logger("squadcode.contract_route_lock")

# HTTP contract types that carry a real endpoint to lock (mirror schema).
_HTTP_TYPES = frozenset({"http_api", "frontend_service", "webhook", "generated_client"})
# Forced re-dos per todo before we stop and defer to Layer B / finalize.
_MAX_REDOS = 2


def enabled(tenant_id: str = "") -> bool:
    """Live flag; default ON (kill switch). 2026-07-22: flipped ON — Layer A is
    the build-time prevention that forces every party onto the contract's
    canonical route as a bounded internal re-do BEFORE any PR opens (the OTP
    cross-repo divergence class). Reads contracts durable-first, so it no longer
    silently no-ops. Never raises."""
    try:
        from flags import is_on
        return is_on("contract_route_lock", tenant_id=tenant_id or None, default=True)
    except Exception as e:
        _log.warning("contract_route_lock_flag_read_failed", error=str(e))
        return True


def _key(method: str, path: str) -> tuple[str, str]:
    return ((method or "").upper(), _cmp_key(path or "/"))


def _is_consumer(contract: dict, pid: str, tidx: Optional[int], tid: str = "") -> bool:
    if not isinstance(contract, dict):
        return False
    return any(_party_matches(c, pid, tidx, tid)
               for c in (contract.get("consumers") or []))


def _canonical(contract: dict) -> Optional[tuple[str, str]]:
    """The one (method, path) every party must emit. None when the contract
    carries no real endpoint (non-HTTP type or unset default)."""
    if (contract.get("type") or "http_api") not in _HTTP_TYPES:
        return None
    ep = contract.get("endpoint")
    if not isinstance(ep, dict):
        return None
    method = (ep.get("method") or "").upper()
    path = ep.get("path") or ""
    if not method or not path or path == "/":
        return None
    return method, path


def _routes_agree(m1: str, p1: str, m2: str, p2: str) -> bool:
    """Method-equal AND paths agree up to a CONTROLLER-PREFIX difference — the
    SAME rule the finalize treaty verifier uses (contract_registry._routes_agree).

    2026-07-23 token-waste fix: a C# producer that (correctly, per the
    framework-aware LAW) emits `[HttpPost("requestotplogin")]` under a
    `[Route("account")]` controller has its route extracted as `/requestotplogin`
    when the class decl sits OUTSIDE the diff hunk — while the contract's full
    path is `/account/requestotplogin`. Those are the SAME endpoint (one path is
    a trailing-segment suffix of the other). route_lock used to EXACT-match, so
    it flagged this correct code as a violation and burned an (expensive)
    re-do — the very tokens the founder lost. A genuinely different action
    (`/account/verifyotplogin`) is NOT a suffix → still a real violation."""
    return routes_agree(m1, p1, m2, p2)   # ONE shared rule (resolve.routes_agree)


def check_party(role: str, canonical: tuple[str, str], facts) -> Optional[dict]:
    """A violation when the party emitted route(s) but NONE agrees with the
    canonical (suffix-tolerant — a dropped controller prefix is NOT drift). None
    when one agrees, or the party emitted nothing (the per-todo gate already
    covers a party that skipped its endpoint). Pure.

    Facts whose path is param-only (`/{p}`, `/`) are ignored — they name no
    route. PRODUCER: any emitted route that is not the contract's is drift
    (a producer todo builds exactly the routes it emits). CONSUMER: only a
    RELATED call counts as drift (same route/wrong verb, same resource/wrong
    path, near-miss action) — a consumer legitimately calls many endpoints and
    an unrelated `GET /details` is no evidence it drifted from `POST /offers`
    (2026-09-05 spec_66215abea: judged on `GET /id`, failed its last attempt,
    shipped anyway with a GREEN check — two verdicts, one truth)."""
    cm, cp = canonical
    emitted = [f for f in facts
               if getattr(f, "method", "") and not is_param_only_path(getattr(f, "url", ""))]
    if not emitted:
        return None
    if any(_routes_agree(cm, cp, f.method, f.url) for f in emitted):
        return None
    if role != "producer":
        emitted = [f for f in emitted if is_related_drift((cm, cp), f.method, f.url)]
        if not emitted:
            return None
    return {
        "role": role,
        "canonical": {"method": canonical[0], "path": canonical[1]},
        "emitted": sorted(f"{(f.method or '').upper()} {f.url}" for f in emitted),
        # Is what the producer wrote a RENAME of the contract's route, or a
        # different route it also builds? "Change the route string to the
        # required value verbatim" is right for a rename and destructive for a
        # sibling — it deletes a route the customer asked for (2026-09-07 hunt).
        "unrelated": bool(role == "producer" and not any(
            is_related_drift((cm, cp), f.method, f.url) for f in emitted)),
    }


def corrective_directive(violations: list[dict]) -> str:
    """The exact-literal re-do directive handed back to the executor.

    ROLE-AWARE (2026-09-06 per-todo-gates audit): a PRODUCER owns exactly the
    route it registers, so "change the route string" is right for it. A
    CONSUMER legitimately calls many endpoints; telling it to "change the
    route string" of what it wrote made the model rewrite an UNRELATED call
    (the sibling `/list` call became `/current`). The consumer line now says
    add/conform the call for THIS contract and touch nothing else."""
    lines = [
        "CONTRACT_ROUTE_LOCK_VIOLATION — your code used a route that does NOT "
        "match the contract. The contract route is LAW; emit its method + path "
        "EXACTLY (character-for-character):",
    ]
    roles = set()
    unrelated = False
    for v in violations:
        c = v["canonical"]
        role = (v.get("role") or "producer")
        roles.add(role)
        cid = f" (contract `{v['contract_id']}`)" if v.get("contract_id") else ""
        if v.get("double_prefix"):
            dp = v["double_prefix"]
            lines.append(
                f"- CONSUMER: DOUBLE BASE PREFIX. This contract{cid} requires "
                f"{c['method']} {c['path']}, but the client's base URL ALREADY "
                f"ends with `{dp}` — your literal repeats it, so the browser "
                f"requests {', '.join(v['emitted'])} and gets a 404. Drop the "
                f"`{dp}` prefix from the URL you pass to the HTTP client (keep "
                f"the base as it is); the full request path must be exactly "
                f"{c['path']}."
            )
            continue
        if role == "consumer":
            lines.append(
                f"- CONSUMER: this contract{cid} requires the call "
                f"{c['method']} {c['path']}  (related call(s) you wrote: "
                f"{', '.join(v['emitted'])}). ADD or CONFORM the call for THIS "
                f"contract so it targets exactly {c['method']} {c['path']}; do "
                f"NOT modify any other call — calls to other endpoints are not "
                f"this contract's and must stay as they are."
            )
        elif v.get("unrelated"):
            # The producer's route is not a RENAME of the contract's — it is a
            # different route it also builds. Ordering a rename here deleted a
            # route the customer asked for (2026-09-07 hunt).
            unrelated = True
            lines.append(
                f"- PRODUCER: this contract{cid} requires {c['method']} "
                f"{c['path']}, which your changes do NOT register. The route(s) "
                f"you did register ({', '.join(v['emitted'])}) are DIFFERENT "
                f"endpoints — keep them exactly as they are and ADD the missing "
                f"one."
            )
        else:
            lines.append(
                f"- PRODUCER: required: {c['method']} {c['path']}{cid}  "
                f"(you wrote: {', '.join(v['emitted'])})"
            )
    if "producer" in roles and not unrelated:
        lines.append(
            "PRODUCER: change the route string to the required value verbatim. "
            "Do NOT rename, abbreviate, translate, or \"improve\" it — the "
            "contract owns the interface."
        )
    elif "producer" in roles:
        lines.append(
            "PRODUCER: ADD the missing route(s) above. Do NOT rename or remove "
            "any route you already registered — those are other endpoints, and "
            "the contract owns only the one it names."
        )
    if "consumer" in roles:
        lines.append(
            "CONSUMER: add/conform ONLY the call for the contract(s) above; do "
            "not modify other calls, and do not rename, abbreviate, translate, "
            "or \"improve\" the contract path — the contract owns the interface."
        )
    return "\n".join(lines)


def _log_double_prefix_suspects(pid: str, facts) -> None:
    """Item 9 (2026-09-06): a consumer literal starting with `/api/` under an
    apiUrl-like head whose value we could NOT resolve is the double-prefix
    class (`${apiUrl}/api/x` → `/api/api/x` at runtime). Advisory, and now the
    LAST resort: once the base is resolvable (`base_url.bases_from_diff` / a
    reachable checkout) the extractor folds it into the fact and
    `double_prefix_violation` gives a real verdict instead of a log line."""
    sus = [f"{(f.method or '').upper()} {f.url}" for f in (facts or [])
           if getattr(f, "double_prefix_suspect", False)]
    if sus:
        _log.warning("contract_route_lock_double_prefix_suspect", pid=pid, calls=sorted(sus)[:8])


def double_prefix_violation(canonical: tuple, facts) -> Optional[dict]:
    """A consumer call whose RESOLVED base URL already carries the contract's
    own leading segments, so the browser would request `/api/api/offers` for a
    contract that says `/api/offers` (2026-09-06 audit S-1).

    `check_party` cannot see this: the emitted path IS the canonical path with
    extra leading segments, which `resolve.paths_agree` deliberately tolerates
    (a C# route extracted without its class `[Route]` prefix is the same
    endpoint). The difference is evidence — only a fact whose base we actually
    RESOLVED is judged here, never a spelling guess. Pure; returns None when
    no such call exists."""
    cm, cp = (canonical[0] or "").upper(), canonical[1] or ""
    from v2.contracts.base_url import double_prefix  # noqa: PLC0415
    from v2.contracts.resolve import routes_agree  # noqa: PLC0415
    # A CONFORMING sibling call in the same diff settles it: the consumer does
    # reach the contract's route, and ordering a rewrite of a call that already
    # exists left the model no edit but an unrelated one (2026-09-06 round-2
    # critic T6 — `check_party` has this short-circuit, this gate did not).
    if any(routes_agree(cm, cp, (getattr(f, "method", "") or ""), getattr(f, "url", "") or "")
           and not double_prefix(getattr(f, "url", ""), cp)
           for f in (facts or [])):
        return None
    hits = []
    for f in (facts or []):
        base = getattr(f, "base_url", "")
        if not base or (getattr(f, "method", "") or "").upper() != cm:
            continue
        dup = double_prefix(getattr(f, "url", ""), cp)
        if dup:
            hits.append((f"{cm} {f.url}", dup))
    if not hits:
        return None
    return {
        "role": "consumer",
        "canonical": {"method": cm, "path": cp},
        "emitted": sorted({e for e, _d in hits}),
        "double_prefix": sorted({d for _e, d in hits})[0],
    }


def find_violations(session: dict, todo: dict, todo_result: dict, projects: dict,
                    spec: Optional[dict] = None, todo_idx: Optional[int] = None) -> list[dict]:
    """Every contract this todo is a party to whose emitted route ≠ canonical.
    Evaluated PER PROJECT SCOPE (2026-09-06: a multi-project todo used to be
    judged as the first milestone's project over a merged diff). Pure-ish
    (reads durable contracts + adapters); never raises."""
    try:
        # DURABLE-FIRST — the contracts live in the specs.contracts column, not
        # session.data (2026-07-22 incident: reading session.data alone found
        # nothing → route_lock silently no-op'd while the finalize gate ran).
        contracts, _loc = load_contracts_durable(session, spec)
        # OBSERVABILITY (2026-07-23): route_lock was silently no-op'ing in prod
        # (spec_89fc5d59: consumer shipped /account/authenticatea-otp vs contract
        # /authenticate-otp, ZERO route_lock events). Every early-return below
        # now says WHY, so the next spec pinpoints the break instead of guessing.
        _sid = str((spec or {}).get("id"))[:16]
        if not contracts:
            _log.warning("contract_route_lock_no_contracts", loc=str(_loc), spec_id=_sid)
            _outcome.record("route_lock", "no_contracts", spec_id=_sid, todo_idx=todo_idx)
            return []
        pid, tidx, tid = _todo_identity(todo, todo_result, todo_idx=todo_idx)
        if tidx is None and not tid:
            _log.warning("contract_route_lock_no_todo_idx", pid=pid)
            _outcome.record("route_lock", "no_todo_idx", spec_id=_sid, pid=pid)
            return []
        from v2.contracts.schema import is_ungrounded  # noqa: PLC0415
        scopes = project_scopes(todo_result, fallback_pid=pid)
        pids = [p for p, _ in scopes] or [pid]
        multi = len(pids) > 1
        parties_by_pid: dict[str, list] = {}
        for p in pids:
            parties_by_pid[p] = [
                (c, role) for c in contracts if not is_ungrounded(c)
                for role in (role_in_scope(c, p, tidx, tid, multi),) if role
            ]
        if not any(parties_by_pid.values()):
            _log.warning(
                "contract_route_lock_no_parties", pid=pid, tidx=tidx,
                tid=tid[:16], n_contracts=len(contracts), scopes=pids,
                party_keys=[
                    {"prod": (c.get("producer") or {}).get("todo_id", "")[:12],
                     "cons": [(x or {}).get("todo_id", "")[:12]
                              for x in (c.get("consumers") or [])]}
                    for c in contracts[:3]])
            _outcome.record("route_lock", "no_parties", spec_id=_sid, pid=pid,
                            tidx=tidx, n_contracts=len(contracts))
            return []
        if not scopes:
            _log.warning("contract_route_lock_no_diff", pid=pid,
                         n_milestones=len(todo_result.get("milestones") or []))
            _outcome.record("route_lock", "no_diff", spec_id=_sid, pid=pid, tidx=tidx)
            return []
        from v2.contracts.registry import (  # noqa: PLC0415
            adapters_for_files,
            consumer_facts_for_diff,
            producer_facts_for_diff,
        )
        out: list[dict] = []
        any_adapter = False
        for pid_s, diff in scopes:
            parties = parties_by_pid.get(pid_s) or []
            if not parties:
                continue
            # FILES FIRST (2026-09-06): every language in the diff is extracted by
            # its own adapter; the project's declared language is only a fallback
            # (a backend row tagged `javascript` used to run the TS adapter over C#
            # and see no routes — enforcement silently off).
            _proj = (projects or {}).get(pid_s) or {}
            if not adapters_for_files(diff.keys()) and not (_proj.get("settings") or {}).get("languages"):
                # LOUD skip — never be silently blind about un-enforced contracts.
                _log.warning("contract_route_lock_no_adapter",
                             pid=pid_s, files=list(diff.keys())[:5],
                             contracts=[c.get("id") for c, _ in parties])
                continue
            any_adapter = True
            prod_facts = producer_facts_for_diff(diff, _proj)
            # `spec_id` lets the consumer adapter read the project's durable
            # checkout for API base declarations this diff does not carry —
            # the last unresolved double-prefix spelling (2026-09-06 critic).
            cons_facts = consumer_facts_for_diff(
                diff, _proj, spec_id=str((spec or {}).get("id") or ""))
            _log_double_prefix_suspects(pid_s, cons_facts)
            for c, role in parties:
                canonical = _canonical(c)
                if canonical is None:
                    continue
                facts = prod_facts if role == "producer" else cons_facts
                v = check_party(role, canonical, facts)
                if v is None and role == "consumer":
                    # The call agrees on the path but the RESOLVED base
                    # repeats it — a 404 that every suffix-tolerant gate calls
                    # a match (2026-09-06 audit S-1).
                    v = double_prefix_violation(canonical, facts)
                if v:
                    v["contract_id"] = c.get("id")
                    v["project_id"] = pid_s
                    out.append(v)
        if not any_adapter:
            _outcome.record("route_lock", "no_adapter", spec_id=_sid, pid=pid, scopes=pids)
        return out
    except Exception as e:
        _log.warning("contract_route_lock_scan_failed", error=str(e))
        _outcome.record("route_lock", "error", err=type(e).__name__)
        return []


def enforce(
    *, session: dict, todo: dict, todo_result: dict, attempt_no: int, projects: dict,
    spec: Optional[dict] = None, todo_idx: Optional[int] = None,
) -> Optional[str]:
    """Binding entry, called from `_after_todo`. Returns a corrective directive
    (caller flips the todo to re-do) when this todo's route diverges from the
    contract AND we're within the re-do budget; None otherwise. Beyond the
    budget it stops forcing (defers to Layer B / finalize) so a framework-forced
    deviation never loops. Never raises."""
    try:
        _sid = str((spec or {}).get("id"))[:16]
        if not todo_result.get("ok"):
            _log.info("contract_route_lock_todo_not_ok", todo_idx=todo_idx)
            _outcome.record("route_lock", "todo_not_ok", spec_id=_sid, todo_idx=todo_idx)
            return None
        tenant = (session.get("tenant_id") or "") if isinstance(session, dict) else ""
        if not enabled(tenant):
            _log.warning("contract_route_lock_disabled", tenant=tenant[:16])
            _outcome.record("route_lock", "disabled", spec_id=_sid, todo_idx=todo_idx)
            return None
        violations = find_violations(session, todo, todo_result, projects,
                                     spec=spec, todo_idx=todo_idx)
        if not violations:
            _log.info("contract_route_lock_no_violations", todo_idx=todo_idx)
            _outcome.record("route_lock", "ok", spec_id=_sid, todo_idx=todo_idx)
            return None
        if int(attempt_no or 1) > _MAX_REDOS:
            _log.warning(
                "contract_route_lock_budget_exhausted",
                attempt_no=attempt_no,
                contracts=[v.get("contract_id") for v in violations],
            )
            _outcome.record("route_lock", "budget_exhausted", spec_id=_sid,
                            todo_idx=todo_idx, attempt_no=attempt_no,
                            contracts=[v.get("contract_id") for v in violations])
            return None
        _log.warning(
            "contract_route_lock_enforced",
            attempt_no=attempt_no,
            violations=[{"contract_id": v.get("contract_id"), "role": v["role"],
                         "canonical": v["canonical"], "emitted": v["emitted"]}
                        for v in violations],
        )
        _outcome.record("route_lock", "redo", spec_id=_sid, todo_idx=todo_idx,
                        attempt_no=attempt_no,
                        contracts=[v.get("contract_id") for v in violations],
                        roles=sorted({v["role"] for v in violations}))
        return corrective_directive(violations)
    except Exception as e:
        _log.warning("contract_route_lock_failed", error=str(e))
        _outcome.record("route_lock", "error", err=type(e).__name__)
        return None
