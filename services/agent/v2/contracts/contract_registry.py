"""v2/contracts/contract_registry.py — cross-spec contract memory (Tier 2).

The per-spec store (`specs.contracts` JSONB) is durable but not queryable across
specs: to answer "does a producer already exist for endpoint X?" you'd have to
scan every spec. This module projects LOCKED http contracts into the
`contract_registry` table and serves point lookups — the memory that lets Squad
notice a consumer calling an endpoint no spec has ever produced (a ghost).

Contract with the rest of the engine:
  * Source of truth stays `specs.contracts`. This table is a REBUILDABLE index,
    never authoritative — losing it degrades to "no cross-spec memory", never to
    a wrong verdict.
  * Endpoints are keyed by `resolve._cmp_key` — the SAME canonical form the AST
    grounding matches on — so the registry can't disagree with the verifier
    about whether two routes are "the same endpoint".
  * Everything is tenant-scoped (cross-spec reads must never leak across
    tenants) and best-effort: any DB failure returns a safe empty result and
    NEVER raises into finalize (I1).
"""
from __future__ import annotations

import functools
import hashlib
import json
from collections.abc import Callable

from v2.contracts import cs_dto_fields as _csdto  # noqa: E402
from v2.contracts import party_scope as _scope  # noqa: E402
from v2.contracts import treaty_support as _ts  # noqa: E402
from v2.contracts.dto_guard import (
    consumer_fields_for,
    contract_response_field_names,
    detect_treaty_violation,
    producer_fields_for,
    treaty_repair_directive,
)
from v2.contracts.full_files import strip_repo as _strip_repo  # noqa: E402
from v2.contracts.registry import (
    consumer_facts_for_diff,
    producer_facts_for_diff,
)
from v2.contracts.resolve import _cmp_key
from v2.contracts.resolve import is_param_only_path as _is_param_only
from v2.contracts.resolve import routes_agree as _routes_agree_shared
from v2.contracts.richness import endpoint_of, is_cross_project_http
from v2.contracts.route_existence import unresolved_call as _rx_unresolved  # noqa: E402
from v2.contracts.schema import _HTTP_TYPES, Contract, party_stable_key
from v2.contracts.treaty_support import UNRESOLVED_ROUTE_RE as _UNRESOLVED_ROUTE_RE  # noqa: F401
from v2.contracts.treaty_support import drift_endpoint_label as _drift_endpoint_label  # noqa: F401
from v2.contracts.treaty_support import drift_honest_note  # noqa: F401
from v2.contracts.treaty_support import endpoint_conform_directive as _endpoint_conform_directive
from v2.contracts.treaty_support import is_unresolved_route as _is_unresolved_route
from v2.contracts.treaty_support import param_only_row as _param_only_row
from v2.contracts.verdict import repairable as _repairable


def _reg_log():
    """Structured logger (lazy import — mirrors verifier.py, avoids any cycle)."""
    from observability.logging import get_logger  # noqa: PLC0415
    return get_logger("squadcode.contract_registry")


def _is_ungrounded_garbage(c_raw: dict) -> bool:
    """A contract grounding tagged `invented` at spec-gen (a hallucinated
    endpoint: absent from all real code, not created by this spec, not produced
    by any other) carries NO binding force — the enforcement surface skips it so
    a garbage contract can neither falsely block a legit merge nor read as a real
    treaty. "توليد عقد زبالة ممنوع" (Founder 2026-07-13)."""
    return isinstance(c_raw, dict) and c_raw.get("grounding") == "invented"


def _endpoint_key(c_raw: dict) -> tuple[str, str]:
    """(METHOD upper, canonical cmp-key path) from a contract's RAW dict —
    reads either the flat `endpoint` or the nested `boundary`. Returns ('','')
    when neither carries a real method+path. Uses the raw dict (not the parsed
    Contract) because `Contract.from_dict` DEFAULTS an endpoint-less contract to
    `GET /`, which must not be mistaken for a real route."""
    ep = endpoint_of(c_raw)          # None unless a real method+path exists
    if not ep:
        return ("", "")
    method, path = ep
    return (method.strip().upper(), _cmp_key(path))


def _schema_hash(method: str, path: str, response_fields: list[str]) -> str:
    """Stable short hash over the contract's shape — endpoint + response field
    set. Lets a later change-detector notice a contract whose shape moved."""
    try:
        basis = json.dumps({
            "ep": [method, path],
            "resp": sorted(response_fields or []),
        }, sort_keys=True)
        return "sha256:" + hashlib.sha256(basis.encode("utf-8")).hexdigest()[:32]
    except Exception:
        return ""


def _response_fields(c_raw: dict, contract: Contract) -> list[str]:
    """Declared response field names (the pinned treaty), if any."""
    try:
        shape = (contract.response_body.to_dict()
                 if contract.response_body is not None else None)
        return sorted(contract_response_field_names(shape))
    except Exception:
        return []


def _was_built_this_spec(c_raw: dict) -> bool:
    """Did THIS spec verifiably build the endpoint the contract names?

    `grounding: invented` means "no existing route matched at spec-gen time" —
    which is exactly what a genuinely NEW endpoint looks like. Skipping it
    unconditionally meant a net-new route this spec actually shipped was never
    registered, so the NEXT spec's consumer of it was condemned as a ghost
    (2026-09-07 hunt). The caller only ever passes contracts that already
    survived `registerable_contracts` (checked by the finalize gate, no failing
    verdict, no unbuilt catch), and the verifier stamps `built_verified` when it
    matched the producer's real facts."""
    return bool(isinstance(c_raw, dict) and c_raw.get("built_verified"))


def _build_registry_rows(
    *,
    spec_id: str,
    tenant_id: str,
    workspace_id: str,
    contracts: list[dict] | None,
) -> list[tuple]:
    """PURE projection: locked HTTP contracts → registry row tuples. No DB, no
    I/O — this is the testable core of `register_spec_contracts`. Non-HTTP /
    endpoint-less / id-less contracts are skipped (nothing to ground). Each row
    is (tenant, workspace, contract_id, spec_id, type, method, path, producer,
    consumers[], response_fields[], schema_hash)."""
    rows: list[tuple] = []
    if not contracts or not spec_id:
        return rows
    for c_raw in contracts:
        if not isinstance(c_raw, dict):
            continue
        try:
            contract = Contract.from_dict(c_raw)
        except Exception:
            continue
        if contract.producer is None or contract.type not in _HTTP_TYPES:
            continue
        if _is_ungrounded_garbage(c_raw) and not _was_built_this_spec(c_raw):
            continue   # a hallucinated endpoint must never GROUND a later spec
        method, path = _endpoint_key(c_raw)
        if not method or not path:
            continue
        cid = str(c_raw.get("id") or "").strip()
        if not cid:
            continue
        resp = _response_fields(c_raw, contract)
        consumers = [
            {"project_id": p.project_id, "todo_id": p.todo_id,
             "todo_idx": p.todo_idx}
            for p in (contract.consumers or [])
        ]
        rows.append((
            tenant_id or "", workspace_id or "", cid, spec_id,
            contract.type, method, path,
            (contract.producer.project_id or ""),
            consumers, resp, _schema_hash(method, path, resp),
        ))
    return rows


def register_spec_contracts(
    *,
    spec_id: str,
    tenant_id: str,
    workspace_id: str = "",
    contracts: list[dict] | None,
) -> int:
    """Upsert every locked HTTP contract of a spec into the registry.

    Idempotent on (tenant_id, contract_id, spec_id): re-finalizing a spec
    overwrites its own rows, never duplicates. Non-HTTP / endpoint-less
    contracts are skipped (nothing to ground). Returns rows written; never
    raises — a registry write must not fail a finalize."""
    rows = _build_registry_rows(
        spec_id=spec_id, tenant_id=tenant_id,
        workspace_id=workspace_id, contracts=contracts)
    if not rows:
        return 0
    try:
        from psycopg2.extras import Json  # noqa: PLC0415

        import db  # noqa: PLC0415
        with db.get_cursor() as cur:
            for r in rows:
                cur.execute(
                    """
                    INSERT INTO contract_registry
                        (tenant_id, workspace_id, contract_id, spec_id, type,
                         method, path, producer_project_id, consumers,
                         response_fields, schema_hash, status)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'locked')
                    ON CONFLICT (tenant_id, contract_id, spec_id)
                    DO UPDATE SET
                        method = EXCLUDED.method,
                        path = EXCLUDED.path,
                        producer_project_id = EXCLUDED.producer_project_id,
                        consumers = EXCLUDED.consumers,
                        response_fields = EXCLUDED.response_fields,
                        schema_hash = EXCLUDED.schema_hash,
                        status = 'locked',
                        updated_at = NOW()
                    """,
                    (r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7],
                     Json(r[8]), Json(r[9]), r[10]),
                )
        return len(rows)
    except Exception as _e:
        # 2026-09-06 audit: a silent `return 0` here made a registry outage
        # indistinguishable from "nothing to register" — the next spec then
        # ghost-checked against an empty registry with no trace of why.
        _reg_log().warning(
            "contract registry write failed (non-fatal) for %s: %s rows lost: %s",
            (spec_id or "?")[:14], len(rows), _e)
        return 0



# `find_producers_for_endpoint` lives in `registry_lookup` (this module sits at
# its size ceiling); re-exported so every existing caller and monkeypatch target
# keeps working.
from v2.contracts.registry_lookup import (  # noqa: E402
    find_producers_for_endpoint,
)
from v2.contracts.registry_lookup import (  # noqa: E402
    lookup_catch as _lookup_catch,
)
from v2.contracts.registry_lookup import (
    lookup_health as _lookup_health,
)

# ── Finalize-time cross-spec CONSUMER audit (Contract-Engine, ghost check) ──
# The registry is WRITTEN at every finalize but, until this, was only READ at
# spec-gen time (spec_generator.find_producers_for_endpoint, to repair the
# producer's own endpoint). So the incident class was invisible AT FINALIZE:
# spec_9b1888 shipped a backend that registered `GET /api/report/bundle-offer-
# purchases` AND a panel that called `POST /api/report/bundleofferreport`
# (fields user/coupon/totalPaid/paymentGateway). The paths+methods differ, so
# no producer exists for the consumer's real call — a GHOST endpoint — yet
# `verify_spec_finalize` never noticed: it is a purely INTRA-spec, single-object
# checker that needs BOTH parties inside ONE contract object in the SAME pass.
#
# This audit closes that hole. For each consumer party it extracts the REAL
# HTTP call it made (method+path, from the consumer todo's diff) and asks the
# cross-spec registry "does ANY producer produce this endpoint?".
#   * nothing back  → `no_registered_producer` (ghost) catch.
#   * a producer    → compare the consumer's read response-fields against the
#                     registered producer's `response_fields` (the treaty) via
#                     detect_treaty_violation → `field_drift` catch.
#
# OBSERVABILITY ONLY. Positive-evidence-only (find_producers_for_endpoint
# docstring): an absent producer is ANNOTATED as a ghost, it NEVER condemns /
# blocks / fails the spec (I1). Pure + best-effort — the producer lookup is
# INJECTED so the pure core is unit-testable with no DB, and any failure yields
# an empty/partial result, never a raise.


def _cons_facts_from_diff(cons_diff: dict, project: dict | None = None):
    """Extract consumer http facts. When a project is supplied, use its language
    adapter; otherwise try every adapter and keep the first that finds a call
    (finalize passes a project; the pure test path can omit it)."""
    if not isinstance(cons_diff, dict) or not cons_diff:
        return []
    if project is not None:
        # FILES FIRST — the ONE shared rule (`registry.consumer_facts_for_diff`):
        # every language in the diff by its own adapter, the project's declared
        # language only as the fallback (2026-09-06 refutation: this helper was
        # still project-first, so a `javascript`-tagged backend with a C# diff
        # was `unverifiable/no_facts` in STEP C — 3 wasted re-runs, RED — while
        # the files-first finalize gate passed the same diff).
        return consumer_facts_for_diff(cons_diff, project)
    from v2.contracts import (  # noqa: PLC0415
        csharp,
        go,
        java,
        php,
        python,
        ruby,
        typescript,
    )
    for adapter in (typescript, csharp, python, go, java, ruby, php):
        try:
            facts = adapter.extract_consumer_facts(cons_diff) or []
        except Exception as _e:
            _reg_log().debug(
                "xspec: adapter %s consumer-fact extract failed: %s",
                getattr(adapter, "__name__", adapter), _e)
            facts = []
        if facts:
            return facts
    return []


def audit_consumer_endpoints(
    *,
    tenant_id: str,
    contracts: list[dict] | None,
    todo_diffs: dict | None = None,
    todo_projects: dict | None = None,
    producer_lookup: Callable[[str, str, str], list[dict]] | None = None,
    spec_id: str = "",
    workspace_id: str = "",
) -> dict:
    """PURE core of the finalize cross-spec consumer audit (testable with no DB).

    For every consumer party of every HTTP contract, resolve its real call
    (method+path) from the consumer's diff and look it up in the cross-spec
    registry via `producer_lookup(tenant_id, method, path)` (defaults to
    `find_producers_for_endpoint`). Records a `no_registered_producer` catch
    when nothing produces it (a ghost), or a `field_drift` catch when a producer
    exists but its registered `response_fields` don't cover the consumer's read
    fields.

    Returns {"checked": <#consumer endpoints audited>, "catches": [ ... ]}.
    OBSERVABILITY ONLY — never raises, never blocks. `checked` is the count of
    consumer endpoints we could actually resolve+look up (so a spec like
    spec_9b1888 shows a non-zero cross-spec check count).
    """
    out: dict = {"checked": 0, "catches": []}
    if not contracts:
        return out
    # A spec must never satisfy its OWN ghost check with the rows it just
    # registered (2026-09-06 audit D3): exclude this spec's registry rows.
    lookup = producer_lookup or (
        lambda t, m, pth: find_producers_for_endpoint(
            t, m, pth, exclude_spec_id=spec_id, workspace_id=workspace_id))
    todo_diffs = todo_diffs or {}
    todo_projects = todo_projects or {}

    def _party_lookup(party, mapping):
        # Mirror verifier._lookup: stable todo_id first, then positional idx.
        if party is None:
            return {}
        if party.todo_id and party.todo_id in mapping:
            return mapping.get(party.todo_id) or {}
        return mapping.get(party.todo_idx) or {}

    for c_raw in contracts:
        if not isinstance(c_raw, dict) or _is_ungrounded_garbage(c_raw):
            continue
        try:
            contract = Contract.from_dict(c_raw)
        except Exception as _e:
            _reg_log().debug("xspec: skipping malformed contract in audit: %s", _e)
            continue
        if contract.type not in _HTTP_TYPES:
            continue
        if _party_lookup(contract.producer, todo_diffs) or _party_lookup(contract.producer, todo_projects):
            # The producer is a todo of THIS spec: the finalize verifier and the
            # producer-impl audit judge it. A registry lookup here (which now
            # excludes this spec's own rows) would call every NEW in-spec
            # endpoint a ghost (2026-09-06 skeptic finding).
            out["checked"] += 1
            continue
        for cons in (contract.consumers or ()):
            try:
                cons_diff = _party_lookup(cons, todo_diffs)
                cons_project = _party_lookup(cons, todo_projects) or None
                facts = _cons_facts_from_diff(cons_diff, cons_project)
                # Resolve the consumer's real endpoint (diff first, then the
                # contract's reconciled route as a fallback).
                method = path = ""
                if facts:
                    # The consumer calls many endpoints: judge it on the call
                    # that AGREES with this contract; only when none does, on
                    # its first route-shaped call (2026-09-06 audit D4 —
                    # `facts[0]` was `GET /api/account/me` for a POST /orders
                    # contract → a fabricated ghost).
                    _rel = [f for f in facts
                            if not _is_param_only(getattr(f, "url", ""))]
                    f0 = next((f for f in _rel if _endpoint_matches(
                        (f.method or ""), (f.url or ""),
                        (contract.endpoint.method or ""), contract.endpoint.path or "")),
                        (_rel[0] if _rel else None))
                    if f0 is not None:
                        method, path = (f0.method or "").upper(), (f0.url or "")
                if not (method and path):
                    try:
                        method = (contract.endpoint.method or "").upper()
                        path = contract.endpoint.path or ""
                    except Exception as _e:
                        _reg_log().debug(
                            "xspec: no fallback endpoint on contract %s: %s",
                            getattr(contract, "id", "?"), _e)
                        method = path = ""
                if not (method and path):
                    continue  # can't get a consumer endpoint → skip, never fabricate
                # Fields the consumer actually READS from the response.
                cons_fields = sorted(consumer_fields_for(cons_diff, method, path))   # per call

                with _lookup_health() as _health:
                    producers = lookup(tenant_id or "", method, path) or []
                _row = _lookup_catch(contract.id, method, path,
                                     party_stable_key(cons), cons_fields,
                                     producers, _health)
                if _row is not None:
                    out["checked"] += 1
                    out["catches"].append(_row)
                    continue
                out["checked"] += 1
                # A producer exists → does its registered treaty cover the
                # fields the consumer reads? (Positive-evidence only: no
                # registered fields means nothing to compare, not a violation.)
                reg_fields: set = set()
                for pr in producers:
                    rf = pr.get("response_fields") if isinstance(pr, dict) else None
                    if isinstance(rf, (list, tuple)):
                        reg_fields |= {str(x) for x in rf}
                if reg_fields and cons_fields:
                    tv = detect_treaty_violation(
                        reg_fields, set(), set(cons_fields))
                    if tv.get("violation") and tv.get("consumer_undeclared"):
                        out["catches"].append({
                            "contract_id": contract.id,
                            "reason": "field_drift",
                            "endpoint": (method, path),
                            "consumer_party": party_stable_key(cons),
                            "consumer_fields": cons_fields,
                            "registered_fields": sorted(reg_fields),
                            "consumer_undeclared": tv.get("consumer_undeclared"),
                        })
            except Exception as _e:
                # One bad consumer must never sink the audit (I1).
                _reg_log().debug("xspec: consumer audit skipped one party: %s", _e)
                continue
    return out


def audit_producer_implementation(
    *,
    contracts: list[dict] | None,
    producer_routes_by_project: dict[str, set[tuple[str, str]]] | None,
    consumer_demand: set[tuple[str, str]] | None = None,
) -> dict:
    """PURE producer-side audit: did the backend actually BUILD the endpoint
    the contract promised? (testable with no DB).

    The treaty verify (`verify_endpoints_against_treaty`) locates the producer's
    delivered code via the contract's `producer.todo_idx`. But that pointer is a
    spec-gen GUESS, and execution builds endpoints wherever it builds them. Prod
    spec_0e908e6f pinned 5 contracts to `producer=todo0`, yet todo0 delivered
    NO_CHANGES and the real backend landed in todo1 — so the verify looked at an
    empty diff, found nothing, and reported `contracts_checked:0` (green) while
    NONE of the 5 promised `/v1/tickets…` endpoints existed anywhere.

    This audit is todo-binding-independent: it checks the treaty endpoint against
    every route the producer's PROJECT actually delivered (`producer_routes_by_
    project[project_id]` = the set of delivered `(METHOD, cmp_key)` across ALL of
    that project's todos). If the project delivered routes but NONE is the treaty
    endpoint → a `no_producer_impl` catch (the promise was never built).

    Positive-evidence only (I1): a project with an EMPTY route index is treated
    as "couldn't see", never as "everything is a ghost" — so an unparsed backend
    never fabricates violations. Returns {"checked": n, "catches": [...]}. Never
    raises, never blocks.
    """
    out: dict = {"checked": 0, "catches": []}
    if not contracts:
        return out
    index = producer_routes_by_project or {}
    demand = consumer_demand or set()
    for c_raw in contracts:
        if not isinstance(c_raw, dict):
            continue
        if not is_cross_project_http(c_raw):
            continue
        # P2.6 (2026-07-22): a net-new contracted endpoint that a CONSUMER
        # actually calls is a BINDING promise — even if grounding tagged it
        # `invented` (for a net-new endpoint "invented" just means "absent from
        # the OLD code", which is exactly what this spec is building). OTP:
        # the frontend called verify-otp; the backend never built it; the
        # contract was `invented` → the never-built check used to skip it and
        # the broken dependency slipped. Now: honor the promise IFF real
        # consumer demand exists. A TRUE hallucination that NO consumer calls
        # (prod /v1/tickets, founder 2026-07-13 "توليد عقد زبالة ممنوع") stays
        # skipped — it can neither block nor read as a treaty.
        if _is_ungrounded_garbage(c_raw) and not _endpoint_demanded(c_raw, demand):
            continue
        t_method, t_path = _endpoint_key(c_raw)   # (METHOD, cmp_key)
        if not (t_method and t_path):
            continue
        try:
            contract = Contract.from_dict(c_raw)
            prod = contract.producer
        except Exception as _e:
            _reg_log().debug("xspec: producer-impl audit skipped malformed: %s", _e)
            continue
        proj = (prod.project_id if prod else "") or ""
        raw_delivered = index.get(proj) or set()
        if not raw_delivered:
            continue  # positive-evidence only: unparsed project ≠ violation
        # Canonicalize the delivered routes to the SAME (METHOD, cmp_key) form
        # as the treaty, so the caller may pass raw extracted paths and a param
        # rename (/x/{id} vs /x/{ticketId}) never reads as "not built".
        delivered = {
            ((m or "").strip().upper(), _cmp_key(p or ""))
            for (m, p) in raw_delivered
        }
        out["checked"] += 1
        # The ONE shared agreement rule (prefix-tolerant, param-agnostic):
        # a correct C# fact whose class `[Route]` prefix sat outside the hunk
        # (`/current` for `/api/NationalDayOffer/current`) is the SAME route,
        # not "never built" (2026-09-06 per-todo-gates audit — exact
        # (method, cmp_key) membership read every prefix-lost fact as a ghost).
        if not any(_routes_agree_shared(t_method, t_path, m, p) for (m, p) in delivered):
            out["catches"].append({
                "contract_id": contract.id,
                "reason": "no_producer_impl",
                "treaty_endpoint": (t_method, t_path),
                "producer_project": proj,
                "delivered_endpoints": sorted(delivered),
            })
    return out


def _grounding_flag_state(tenant_id: str) -> str:
    """"on"|"off"|"?" for prompt-grounding-v2 (Edit A) on this tenant, so the
    invention-suspect metric can be split by grounding on/off (the A/B signal).
    Never raises."""
    try:
        from flags import is_on  # noqa: PLC0415
        return "on" if is_on("prompt_grounding_v2",
                             tenant_id=(tenant_id or None), default=True) else "off"
    except Exception as _gfe:  # noqa: BLE001
        _reg_log().debug("grounding flag state read failed: %s", _gfe)
        return "?"


def route_existence_check(
    *, tenant_id: str, todo_diffs: dict | None,
    todo_projects: dict | None, extra_projects: list | None = None,
    producer_pool: list | None = None,
) -> dict:
    """Consumer→producer route-existence check, contract-INDEPENDENT.

    Pools the routes every producer project SERVES — this-spec delivered
    routes ∪ fresh atlas `producer_routes_for` for every project in the spec
    AND every `extra_projects` entry (2026-09-06: a single-project frontend
    spec has NO backend in the spec, so the pool must reach the tenant's
    other projects or the check is blind exactly when it matters) — then
    resolves every consumer HTTP call in the spec's diffs against them via
    `route_existence_verdict`.

    Returns {"fired": [tags], "absent": [tags], "catches": [...]} where each
    catch is `{"reason": "route_not_served", "endpoint": "GET /x", ...}` for a
    MISMATCH (the resource exists on a producer but NOT at the called path —
    the 404 class). `producer_pool` injects the served routes (pure/test
    path; skips the atlas). Never raises."""
    import time  # noqa: PLC0415

    from v2.contracts.route_existence import (  # noqa: PLC0415
        route_existence_verdict,
        route_fresh,
    )
    now = time.time()
    pooled: list[dict] = []
    if producer_pool is not None:
        pooled = [
            ({"path": r.get("path", ""), "rel": bool(r.get("rel"))} if isinstance(r, dict)
             else {"path": str(r)})
            for r in producer_pool
        ]
    else:
        # A leading-param route ({funnelId}/structure, class [Route] outside the hunk) is
        # PRESENCE evidence for the rel suffix-fold (spec_464cbc589 false positive, fix #4).
        from v2.contracts import route_auth as _ra  # noqa: PLC0415
        for _routes in _producer_routes_by_project(todo_diffs, todo_projects, _ra.enabled(tenant_id)).values():
            for _m, _path in _routes:
                if _path:  # diff-sourced → rel: route-existence may suffix-fold a relative C# route
                    pooled.append({"path": _path, "rel": True})
        _seen: set = set()
        _cands = list((todo_projects or {}).values()) + list(extra_projects or [])
        for _proj in _cands:
            if not isinstance(_proj, dict):
                continue
            _pid = _proj.get("id") or ""
            if not _pid or _pid in _seen:
                continue
            _seen.add(_pid)
            try:
                from atlas.db import producer_routes_for  # noqa: PLC0415
                for _r in (producer_routes_for(
                        tenant_id, workspace_id=_proj.get("workspace_id") or "",
                        project_id=_pid) or []):
                    if route_fresh(_r, now_ts=now):
                        pooled.append({"path": _r.get("path", "")})
            except Exception as _ae:  # noqa: BLE001
                _reg_log().debug("route_existence atlas skip %s: %s", _pid, _ae)
    out: dict = {"fired": [], "absent": [], "catches": [], "pooled": len(pooled),
                 "consumer_calls": 0}
    if not pooled:
        # BLIND: no producer route is known (atlas cold/empty and this spec
        # delivered none), so a consumer call cannot be judged either way.
        # Counting the calls lets the caller tell "nothing to check" (no calls
        # → a clean GREEN is honest) from "could not check" (calls present →
        # `skipped`, never a GREEN that claims a verification that did not
        # run — 2026-09-06 live: the degraded 5-project spec_98b4aee9c25).
        for _tk, _diff in (todo_diffs or {}).items():
            _proj = (todo_projects or {}).get(_tk)
            try:
                _fs = _cons_facts_from_diff(_diff, _proj if isinstance(_proj, dict) else None) or []
            except Exception as _be:  # noqa: BLE001
                _reg_log().debug("route_existence blind fact count skipped: %s", _be)
                _fs = []
            out["consumer_calls"] += len([f for f in _fs if getattr(f, "url", "")])
        if out["consumer_calls"]:
            out["skipped"] = "no_producer_routes"
        return out
    # Which consumer calls resolve to NO served route at that path? `mismatch`
    # = the resource exists on a producer but not at the called path → the
    # likely-INVENTED class (TICKET-404) route_existence exists to catch.
    # `absent` = resource nowhere → could be genuinely new / external → silent.
    for _tk, _diff in (todo_diffs or {}).items():
        _proj = (todo_projects or {}).get(_tk)
        _proj = _proj if isinstance(_proj, dict) else None
        try:
            _facts = _cons_facts_from_diff(_diff, _proj) or []
        except Exception as _ce:  # noqa: BLE001
            _reg_log().debug("route_existence consumer facts skipped: %s", _ce)
            _facts = []
        for _f in _facts:
            _url = getattr(_f, "url", "") or ""
            if not _url:
                continue
            out["consumer_calls"] += 1
            _v = route_existence_verdict(_url, pooled)
            _tag = f"{getattr(_f, 'method', '')} {_url}"
            if _v == "mismatch" and _rx_unresolved(_f, _url, pooled, _tag, out, _diff):   # contract-unresolved-info
                continue
            if _v == "mismatch":
                if _tag not in out["fired"]:
                    out["fired"].append(_tag)
                    out["catches"].append({
                        "reason": "route_not_served",
                        "endpoint": _tag,
                        "consumer_project": (_proj or {}).get("id", ""),
                        "file": getattr(_f, "file_path", "") or "",
                    })
            elif _v == "absent" and _tag not in out["absent"]:
                out["absent"].append(_tag)
    # Expose the pooled producer paths (additive; shadow/zero-contract callers
    # ignore it) so an enforce/re-do caller can name the producer's REAL routes
    # for the mismatched resource in a realign directive.
    out["pool"] = [p.get("path", "") for p in pooled if p.get("path")]
    return out


def _route_existence_shadow(
    *, tenant_id: str, todo_diffs: dict | None,
    todo_projects: dict | None, spec_id: str,
) -> None:
    """SHADOW (log-only) wrapper of `route_existence_check` for specs WITH
    contracts (the contract-driven audits above carry the verdict there).
    Flag `route_existence`, default OFF. Never raises, never blocks (I1)."""
    try:
        from flags import is_on  # noqa: PLC0415
        if not is_on("route_existence", tenant_id=(tenant_id or None),
                     default=True):
            return
    except Exception as _fe:  # noqa: BLE001
        _reg_log().debug("route_existence flag read failed: %s", _fe)
        return
    res = route_existence_check(
        tenant_id=tenant_id, todo_diffs=todo_diffs, todo_projects=todo_projects)
    if not res.get("pooled"):
        return
    fired, absent = res.get("fired") or [], res.get("absent") or []
    _reg_log().info(
        "route_existence SHADOW for %s (non-blocking): mismatch(would_fire)=%s "
        "invention_suspect(absent)=%s grounding_v2=%s | mismatch_calls=%s "
        "absent_calls=%s",
        (spec_id or "?")[:14], len(fired), len(absent),
        _grounding_flag_state(tenant_id), fired[:6], absent[:6])


def run_zero_contract_route_check(
    *, tenant_id: str, todo_diffs: dict | None, todo_projects: dict | None,
    spec_id: str, tenant_projects: list | None, force: bool = False,
) -> dict:
    """Finalize entry for specs that carry NO contracts (single-project specs,
    2026-09-06 spec_5bc72e4836e — literally "the frontend paths don't match the
    backend" — ran with `contract_route_lock_no_contracts` and no registry
    check at all). Runs `route_existence_check` with the pool widened to every
    project of the tenant, logs one line, and returns its catches so finalize
    can post the contract-compliance status RED on the PR. Flag
    `route_existence` (same rollout switch as the shadow) — except with
    `force`, which flips only the DEFAULT to on (an explicit `route_existence=
    off` flag still wins, so the kill switch survives). `force` is for a spec
    whose contracts were WAIVED by the spec-gen degrade: this check is then
    the ONLY enforcement it will ever get, and a rollout flag that defaults
    off silently made "enforcement moves to finalize" untrue for every tenant
    without the flag (2026-09-06 live: 6 zero-contract multi-project specs in
    7 days, up to 5 projects each). Never raises."""
    try:
        from flags import is_on  # noqa: PLC0415
        # Default ON for every tenant (owner rule 2026-11-09, flagship2); `force`
        # is kept for callers but no longer changes the default. A route_existence
        # row = false is still the kill switch.
        if not is_on("route_existence", tenant_id=(tenant_id or None),
                     default=True):
            return {"fired": [], "absent": [], "catches": [], "pooled": 0,
                    "skipped": "flag_off"}
    except Exception as _fe:  # noqa: BLE001
        _reg_log().debug("route_existence flag read failed: %s", _fe)
        return {"fired": [], "absent": [], "catches": [], "pooled": 0,
                "skipped": "flag_error"}
    try:
        res = route_existence_check(
            tenant_id=tenant_id, todo_diffs=todo_diffs,
            todo_projects=todo_projects, extra_projects=tenant_projects)
    except Exception as _e:  # noqa: BLE001
        _reg_log().warning("route_existence zero-contract check failed "
                           "(non-fatal) for %s: %s", (spec_id or "?")[:14], _e)
        return {"fired": [], "absent": [], "catches": [], "pooled": 0,
                "skipped": "error"}
    _reg_log().info(
        "route_existence ZERO-CONTRACT for %s: pooled=%s mismatch=%s absent=%s "
        "| mismatch_calls=%s",
        (spec_id or "?")[:14], res.get("pooled", 0),
        len(res.get("fired") or []), len(res.get("absent") or []),
        (res.get("fired") or [])[:6])
    return res


def run_finalize_consumer_audit(
    *,
    tenant_id: str,
    contracts: list[dict] | None,
    todo_diffs: dict | None = None,
    todo_projects: dict | None = None,
    spec_id: str = "",
    workspace_id: str = "",
) -> dict:
    """Finalize wiring for the cross-spec consumer audit: runs the pure
    `audit_consumer_endpoints`, logs a one-line summary via the structured
    logger (never print), and returns its result. Best-effort — any failure
    yields an empty result, NEVER raises and NEVER blocks the spec (I1)."""
    try:
        res = audit_consumer_endpoints(
            tenant_id=tenant_id, contracts=contracts,
            todo_diffs=todo_diffs, todo_projects=todo_projects, spec_id=spec_id,
            workspace_id=workspace_id)
    except Exception as _e:
        _reg_log().warning(
            "xspec consumer audit failed (non-fatal) for %s: %s",
            (spec_id or "?")[:14], _e)
        res = {"checked": 0, "catches": []}
    # Producer side: did the backend actually BUILD each promised endpoint,
    # anywhere in its project? (todo-binding-independent — see
    # audit_producer_implementation). Rides the same finalize call; merged into
    # the same checked/catches so the receipt surfaces both mismatch directions.
    try:
        prod_index = _producer_routes_by_project(todo_diffs, todo_projects)
        pres = audit_producer_implementation(
            contracts=contracts, producer_routes_by_project=prod_index,
            consumer_demand=_consumer_demand(todo_diffs, todo_projects))
        res["checked"] = int(res.get("checked") or 0) + int(pres.get("checked") or 0)
        res["catches"] = list(res.get("catches") or []) + list(pres.get("catches") or [])
    except Exception as _e:
        _reg_log().warning(
            "xspec producer-impl audit failed (non-fatal) for %s: %s",
            (spec_id or "?")[:14], _e)
    catches = res.get("catches") or []
    if catches:
        ghosts = sum(1 for c in catches
                     if c.get("reason") == "no_registered_producer")
        unbuilt = sum(1 for c in catches
                      if c.get("reason") == "no_producer_impl")
        _reg_log().info(
            "xspec audit: checked %s endpoint(s), %s catch(es) "
            "(%s ghost, %s never-built) for %s (NON-BLOCKING)",
            res.get("checked", 0), len(catches), ghosts, unbuilt,
            (spec_id or "?")[:14])
    # Contract-INDEPENDENT route-existence shadow (catches the no_diff/no-contract
    # gold gap the audits above miss). Log-only, flag-gated, never blocks.
    try:
        _route_existence_shadow(
            tenant_id=tenant_id, todo_diffs=todo_diffs,
            todo_projects=todo_projects, spec_id=spec_id)
    except Exception as _re_err:  # noqa: BLE001
        _reg_log().debug("route_existence shadow failed (%s): %s",
                         (spec_id or "?")[:14], _re_err)
    return res


def _producer_routes_by_project(
    todo_diffs: dict | None, todo_projects: dict | None, keep_weak: bool = False,
) -> dict[str, set[tuple[str, str]]]:
    """Build {project_id: {(METHOD, path), ...}} of every route delivered
    across ALL todos, grouped by the todo's project. Feeds the
    todo-binding-independent producer audit. Best-effort: a todo whose diff or
    project won't parse simply contributes nothing."""
    index: dict[str, set[tuple[str, str]]] = {}
    for todo_key, diff in (todo_diffs or {}).items():
        project = (todo_projects or {}).get(todo_key)
        proj_id = (project or {}).get("id") if isinstance(project, dict) else None
        if not proj_id:
            continue
        try:
            facts = _producer_facts_from_diff(diff, project) or []
        except Exception as _e:
            _reg_log().debug(
                "xspec: producer route index skipped one todo (%s): %s",
                proj_id, _e)
            facts = []
        for f in facts:
            m = (getattr(f, "method", "") or "").strip().upper()
            u = getattr(f, "url", "") or ""
            if m and u and (keep_weak or not _ts.weak_route(u)):
                index.setdefault(proj_id, set()).add((m, u))
    return index


def _endpoint_demanded(c_raw: dict, demand) -> bool:
    """A contract endpoint is DEMANDED when a consumer todo's real call agrees
    with it (`resolve.routes_agree` — the ONE suffix-tolerant rule every gate
    shares, matching the finalize verifier's `_invented_is_demanded`)."""
    from v2.contracts.resolve import routes_agree  # noqa: PLC0415
    t_method, t_path = _endpoint_key(c_raw)
    if not (t_method and t_path):
        return False
    return any(routes_agree(t_method, t_path, m, p) for (m, p) in (demand or ()))


def _consumer_demand(
    todo_diffs: dict | None, todo_projects: dict | None,
) -> set[tuple[str, str]]:
    """Flat set of (METHOD, cmp_key) endpoints ANY consumer todo actually calls
    — the real cross-repo DEMAND. P2.6 uses it to tell a net-new promise a
    consumer depends on (enforce the producer to build it) from a hallucinated
    endpoint nobody calls (stays skipped). Best-effort; canonical cmp_key form."""
    demand: set[tuple[str, str]] = set()
    for todo_key, diff in (todo_diffs or {}).items():
        project = (todo_projects or {}).get(todo_key)
        project = project if isinstance(project, dict) else None
        try:
            facts = _cons_facts_from_diff(diff, project) or []
        except Exception as _e:
            _reg_log().debug("xspec: consumer demand skipped one todo: %s", _e)
            facts = []
        for f in facts:
            m = (getattr(f, "method", "") or "").strip().upper()
            u = getattr(f, "url", "") or ""
            if m and u:
                demand.add((m, _cmp_key(u)))
    return demand


# ── STEP C — two-sided treaty verify + bounded internal REPAIR ──────────────
# The consumer audit above is OBSERVABILITY only. This is the guarantee: a
# spec may NEVER ship a producer/consumer mismatch on a CROSS-PROJECT HTTP
# endpoint. We verify BOTH sides against the FROZEN treaty (the contract's
# pinned response + the cross-spec registry), and on ANY drift we trigger an
# INTERNAL RE-EXECUTION of the drifted todo with a hard directive to conform —
# bounded, re-verified each pass (REPAIR > BLOCK, I3). We NEVER show the
# customer a contract rejection (I1): worst case is an honest "couldn't fully
# verify" note after the repair budget is exhausted, never a hard block.
#
# Scoped to CROSS-PROJECT HTTP endpoints (`is_cross_project_http`) to bound the
# blast radius — the spec_9b1888 class is exactly two repos + two independent
# executions with nothing but the treaty to hold them together.


def _producer_facts_from_diff(prod_diff: dict, project: dict | None = None):
    """Producer-side mirror of `_cons_facts_from_diff`: extract emitted endpoint
    registrations (method+path) from the producer todo's diff via the project's
    language adapter, or try every adapter when no project is supplied."""
    if not isinstance(prod_diff, dict) or not prod_diff:
        return []
    if project is not None:
        # FILES FIRST via the shared `registry.producer_facts_for_diff` (see
        # `_cons_facts_from_diff`).
        return producer_facts_for_diff(prod_diff, project)
    from v2.contracts import (  # noqa: PLC0415
        csharp,
        go,
        java,
        php,
        python,
        ruby,
        typescript,
    )
    for adapter in (csharp, typescript, python, go, java, ruby, php):
        try:
            facts = adapter.extract_producer_facts(prod_diff) or []
        except Exception as _e:
            _reg_log().debug(
                "xspec: adapter %s producer-fact extract failed: %s",
                getattr(adapter, "__name__", adapter), _e)
            facts = []
        if facts:
            return facts
    return []


def _endpoint_matches(fact_method: str, fact_path: str,
                      treaty_method: str, treaty_path: str) -> bool:
    """A producer/consumer emitted call conforms to the treaty endpoint when
    method matches (case-insensitive) AND the paths unify on the canonical
    cmp-key (so `/x/{id}` and `/x/{formId}` are the same route) OR agree up to a
    controller-prefix difference (risk #3 — a C# route extracted without its
    class `[Route("account")]` prefix vs a consumer's full `/account/...`).
    The TREATY is the declared side and the FACT the extracted side of the
    shared rule — an `ANY` producer fact (Django `path()`, Go `HandleFunc`)
    is a wildcard only in that position (2026-09-06 merge critic 3(iii):
    fact-first made every Django producer RED at STEP C while the per-todo
    gates, declared-first, passed it)."""
    return _routes_agree(treaty_method, treaty_path, fact_method, fact_path)


# Unresolved-route / row / note helpers live in treaty_support (re-exported).


def _routes_agree(m1: str, p1: str, m2: str, p2: str) -> bool:
    """The ONE shared agreement rule — `resolve.routes_agree` (method-equal,
    controller-prefix-tolerant, param-agnostic, version-template-aware,
    all-param suffix refused). This used to be a stale FORK (exact-suffix,
    no `_segs_match`, no all-param refusal) that the live STEP C treaty
    verify still called: a `/{p}` fact "agreed" with every route and a
    `v{p}` template agreed with nothing (2026-09-06 per-todo-gates audit)."""
    return _routes_agree_shared(m1, p1, m2, p2)


def _judgeable_facts(facts) -> tuple[list, bool]:
    """(facts that NAME a route, all_param_only). A fact whose path has no
    static segment (`/{p}` from a `[HttpGet("{id}")]` whose class `[Route]`
    sat outside the hunk; `${base}/${id}`) names no route — it can neither
    conform nor drift, so it is dropped BEFORE judging. An ALL-param-only
    fact set is UNVERIFIABLE, never conformance (2026-09-06 per-todo-gates
    audit: under the exact-suffix fork `/{p}` read as conforming to every
    treaty; under the shared rule alone it would read as wrong_endpoint and
    trigger a wrong repair)."""
    kept = [f for f in (facts or []) if not _is_param_only(getattr(f, "url", "") or "")]
    return kept, bool(facts) and not kept


def _treaty_response_fields(contract: Contract, registry_fields: set[str]) -> set[str]:
    """The FROZEN response-field treaty for an endpoint: the contract's own
    pinned response body if it declares one, else the fields the cross-spec
    registry recorded for a producer of this endpoint. Empty => no treaty to
    enforce (nothing to compare against)."""
    try:
        shape = (contract.response_body.to_dict()
                 if contract.response_body is not None else None)
        pinned = set(contract_response_field_names(shape))
    except Exception as _e:
        _reg_log().debug("xspec: pinned-response read failed: %s", _e)
        pinned = set()
    return pinned or (registry_fields or set())


def verify_endpoints_against_treaty(
    *,
    tenant_id: str,
    contracts: list[dict] | None,
    todo_diffs: dict | None = None,
    todo_projects: dict | None = None,
    producer_lookup: Callable[[str, str, str], list[dict]] | None = None,
    workspace_id: str = "",
    party_full_files: dict | None = None,
) -> dict:
    """PURE two-sided treaty check (STEP C core, testable with no DB).

    For every CROSS-PROJECT HTTP contract, compare BOTH the producer's and the
    consumer's emitted code against the FROZEN treaty (pinned response fields +
    the registry-recorded producer route):
      * producer must implement the treaty's method+path and RETURN the treaty
        response fields;
      * consumer must call the treaty's method+path and READ ONLY treaty fields.
    Drift kinds recorded per side: `wrong_endpoint` (method/path mismatch or a
    ghost with no registered producer) and `field_drift`.

    Returns {"checked": n, "drift": [ {contract_id, side, party_key, reason,
    treaty_endpoint, emitted_endpoint, directive, ...}, ... ]}. Each drift row
    carries a ready-to-inject `directive` (from `treaty_repair_directive` /
    an endpoint-conform instruction) so the repair caller need not re-derive it.
    OBSERVABILITY-SHAPED — never raises, never blocks; the *caller* decides to
    repair. `party_key` names the todo the caller must re-execute."""
    out: dict = {"checked": 0, "drift": []}
    if not contracts:
        return out
    lookup = producer_lookup or (
        lambda t, m, pth: find_producers_for_endpoint(t, m, pth, workspace_id=workspace_id))
    todo_diffs = todo_diffs or {}
    todo_projects = todo_projects or {}
    # Consumer DEMAND, computed once and lazily: an `invented` contract that a
    # consumer diff actually CALLS is verified + repaired like any other
    # (2026-09-06 refutation: STEP C skipped every invented contract
    # unconditionally while the finalize verifier bound the demanded ones —
    # the spec went RED naming the producer with no repair path).
    _demand_cache: list = []

    def _demand() -> set:
        if not _demand_cache:
            _demand_cache.append(_consumer_demand(todo_diffs, todo_projects))
        return _demand_cache[0]

    def _party_lookup(party, mapping):
        if party is None:
            return {}
        if party.todo_id and party.todo_id in mapping:
            return mapping.get(party.todo_id) or {}
        return mapping.get(party.todo_idx) or {}

    for c_raw in contracts:
        if not isinstance(c_raw, dict):
            continue
        if _is_ungrounded_garbage(c_raw) and not _endpoint_demanded(c_raw, _demand()):
            continue
        try:
            contract = Contract.from_dict(c_raw)
        except Exception as _e:
            _reg_log().debug("xspec: skipping malformed contract in treaty verify: %s", _e)
            continue
        if not is_cross_project_http(c_raw):
            continue
        try:
            t_method = (contract.endpoint.method or "").upper()
            t_path = contract.endpoint.path or ""
        except Exception as _e:
            _reg_log().debug("xspec: treaty endpoint read failed: %s", _e)
            t_method = t_path = ""
        if not (t_method and t_path):
            continue

        # Registry treaty (fields the producer ROW recorded for this route).
        registry_fields: set = set()
        for pr in (lookup(tenant_id or "", t_method, t_path) or []):
            rf = pr.get("response_fields") if isinstance(pr, dict) else None
            if isinstance(rf, (list, tuple)):
                registry_fields |= {str(x) for x in rf}
        treaty_fields = _treaty_response_fields(contract, registry_fields)

        # ── Producer side ──────────────────────────────────────────────
        prod = contract.producer
        _prod_concrete: set = set()   # producer's real routes (diff-vs-diff net)
        _producer_diverged = False
        if prod is not None:
            try:
                prod_diff = _party_lookup(prod, todo_diffs)
                prod_project = _party_lookup(prod, todo_projects) or None
                pfacts = _producer_facts_from_diff(prod_diff, prod_project)
                pfacts, _p_param_only = _judgeable_facts(pfacts)
                # FULL-FILE FALLBACK (2026-09-13): a diff-only extract loses a C#
                # class-level `[Route(...)]` prefix that sits OUTSIDE the changed
                # hunk → every fact reads param-only / no-facts → a FALSE
                # `unverifiable` drift that forced a needless repair/"revising"
                # loop (0 wrong_endpoint, 100% unverifiable/no_facts in prod). When
                # the diff yielded nothing judgeable, re-extract from the FULL
                # current file (the whole-file blob resolves the class prefix). Only
                # this false-drift path is touched; a real wrong_endpoint keeps its
                # diff facts.
                _prod_full = _strip_repo(_party_lookup(prod, party_full_files)) if party_full_files else {}
                if (not pfacts or _p_param_only) and _prod_full:
                    _ff, _ff_param_only = _judgeable_facts(
                        _producer_facts_from_diff(_prod_full, prod_project))
                    if _ff:
                        pfacts, _p_param_only = _ff, _ff_param_only
                _prod_concrete = {
                    ((f.method or "").upper(), _cmp_key(f.url or ""))
                    for f in pfacts
                    if getattr(f, "url", "") and not _is_unresolved_route(f.url)}
                if _p_param_only:
                    out["checked"] += 1
                    out["drift"].append(_param_only_row(
                        contract.id, "producer", prod, t_method, t_path))
                elif not pfacts and prod_diff:
                    # The producer todo CHANGED code but we couldn't extract any
                    # route registration → we cannot CONFIRM it registered the
                    # treaty endpoint. "No facts" must NOT read as pass (risk #2,
                    # fail-closed): record UNVERIFIABLE so strict mode blocks the
                    # merge rather than shipping an unconfirmed green.
                    # `no_facts` (2026-08-18, spec_4092b8c4): unlike a dynamic
                    # route, a no-facts row IS repairable — it covers the case
                    # where the producer genuinely never registered the endpoint
                    # (v1API shipped a service-layer edit only; the consumer
                    # calls a route that does not exist). The repair loop keys
                    # on this to re-execute instead of P1.5-skipping.
                    out["checked"] += 1
                    out["drift"].append({
                        "contract_id": contract.id,
                        "side": "producer",
                        "party_key": party_stable_key(prod),
                        "reason": "unverifiable",
                        "unverifiable": True,
                        "no_facts": True,
                        "treaty_endpoint": (t_method, t_path),
                        "emitted_endpoint": ("", ""),
                        "directive": _endpoint_conform_directive(
                            "producer", t_method, t_path, "", ""),
                    })
                elif pfacts:
                    out["checked"] += 1
                    conforms = any(
                        _endpoint_matches(f.method, f.url, t_method, t_path)
                        for f in pfacts)
                    if not conforms:
                        _producer_diverged = True
                        p0 = pfacts[0]
                        # Risk #3: a route that interpolates a constant from
                        # another file can't be judged wrong — mark UNVERIFIABLE.
                        _unres = all(_is_unresolved_route(f.url or "") for f in pfacts)
                        out["drift"].append({
                            "contract_id": contract.id,
                            "side": "producer",
                            "party_key": party_stable_key(prod),
                            "reason": "unverifiable" if _unres else "wrong_endpoint",
                            "unverifiable": bool(_unres),
                            "treaty_endpoint": (t_method, t_path),
                            "emitted_endpoint": ((p0.method or "").upper(), p0.url or ""),
                            "directive": _endpoint_conform_directive(
                                "producer", t_method, t_path,
                                (p0.method or "").upper(), p0.url or ""),
                        })
                    elif treaty_fields:
                        prod_fields = producer_fields_for(prod_diff, t_method, t_path)   # per action, unknown = set()
                        tv = detect_treaty_violation(treaty_fields, prod_fields, set())
                        if tv.get("violation") and _ts.required_missing(tv, contract):
                            out["drift"].append({
                                "contract_id": contract.id,
                                "side": "producer",
                                "party_key": party_stable_key(prod),
                                "reason": "field_drift",
                                "treaty_endpoint": (t_method, t_path),
                                "treaty_fields": sorted(treaty_fields),
                                "producer_missing": _ts.required_missing(tv, contract),
                                "directive": treaty_repair_directive(tv),
                            })
                        # the returned C# DTO's wire names (full files)
                        _csdto.append_field_drift(out, contract, prod, prod_diff, party_full_files, t_method, t_path)
            except Exception as _e:
                _ts.log_error(out, contract.id, "producer", prod, t_method, t_path, _e)

        # ── Consumer side(s) ───────────────────────────────────────────
        for cons in (contract.consumers or ()):
            if not (cons and cons.project_id
                    and prod is not None
                    and cons.project_id != prod.project_id):
                continue  # only cross-project consumers
            try:
                cons_diff = _party_lookup(cons, todo_diffs)
                cons_project = _party_lookup(cons, todo_projects) or None
                cfacts = _cons_facts_from_diff(cons_diff, cons_project)
                cfacts, _c_param_only = _judgeable_facts(cfacts)
                # FULL-FILE FALLBACK (2026-09-13, consumer mirror): a TS/C# call
                # whose base-path/route const sits outside the hunk extracts as
                # param-only / no-facts → false `unverifiable`. Re-extract from the
                # full file when the diff yielded nothing judgeable.
                _cons_full = _strip_repo(_party_lookup(cons, party_full_files)) if party_full_files else {}
                if (not cfacts or _c_param_only) and _cons_full:
                    _cff, _cff_param_only = _judgeable_facts(
                        _cons_facts_from_diff(_cons_full, cons_project))
                    if _cff:
                        cfacts, _c_param_only = _cff, _cff_param_only
                if _scope.sibling_cover(contract, cons, cfacts, t_method, t_path, todo_diffs=todo_diffs, out=out, todo_projects=todo_projects, full_files=party_full_files, extract=_cons_facts_from_diff, where="treaty"):
                    continue  # a same-project sibling party calls it
                if _c_param_only:
                    out["checked"] += 1
                    out["drift"].append(_param_only_row(
                        contract.id, "consumer", cons, t_method, t_path))
                    continue
                if not cfacts:
                    if cons_diff:
                        # Consumer todo changed code but no call extracted →
                        # can't confirm it calls the treaty endpoint (risk #2).
                        # `no_facts`: repairable (see producer branch above) —
                        # a re-run with the conform directive can emit the call
                        # in an extractable shape; a dynamic route can't.
                        out["checked"] += 1
                        out["drift"].append({
                            "contract_id": contract.id,
                            "side": "consumer",
                            "party_key": party_stable_key(cons),
                            "reason": "unverifiable",
                            "unverifiable": True,
                            "no_facts": True,
                            "treaty_endpoint": (t_method, t_path),
                            "emitted_endpoint": ("", ""),
                            "directive": _endpoint_conform_directive(
                                "consumer", t_method, t_path, "", ""),
                        })
                    continue
                out["checked"] += 1
                f0 = next((f for f in cfacts if _endpoint_matches(
                    (f.method or ""), (f.url or ""), t_method, t_path)), cfacts[0])
                c_method, c_path = (f0.method or "").upper(), (f0.url or "")
                if not _endpoint_matches(c_method, c_path, t_method, t_path):
                    # Risk #3 + tri-state proof rule: treaty_support decides
                    # stale_contract / unverifiable / wrong_endpoint.
                    out["drift"].append(_ts.consumer_mismatch_row(
                        out, contract.id, cons, cfacts, cons_diff, t_method, t_path,
                        c_method, c_path, _prod_concrete, _producer_diverged, siblings=contracts))
                    continue
                # ── diff-vs-diff net (risk #2, 2026-07-22) ── even when the
                # consumer matches the (possibly stale / incomplete) treaty
                # path, it must ALSO agree with the producer's REAL route. When
                # the producer built a concrete route the consumer doesn't call,
                # flag it — this catches drift the treaty-endpoint comparison
                # misses (the finalize gate's diff-vs-diff blind spot in STEP C).
                _agrees_with_prod = any(
                    _routes_agree(c_method, c_path, pm, pp)
                    for (pm, pp) in _prod_concrete)
                # …but only when the PRODUCER itself conforms to the treaty. A
                # producer that already diverged is not the reference: pointing
                # the correct consumer at its wrong route put TWO contradictory
                # directives in one result — "producer, conform to the contract"
                # and "consumer, adopt the producer's route" (2026-09-07 probe
                # of the http_method_names shape). The producer conforms first.
                if (_prod_concrete and not _agrees_with_prod
                        and not _producer_diverged
                        and not _is_unresolved_route(c_path)):
                    _p0m, _p0p = sorted(_prod_concrete)[0]
                    out["drift"].append({
                        "contract_id": contract.id,
                        "side": "consumer",
                        "party_key": party_stable_key(cons),
                        "reason": "wrong_endpoint",
                        "treaty_endpoint": (_p0m, _p0p),
                        "emitted_endpoint": (c_method, c_path),
                        "directive": _endpoint_conform_directive(
                            "consumer", _p0m, _p0p, c_method, c_path),
                    })
                    continue
                if treaty_fields:
                    cons_fields = consumer_fields_for(cons_diff, t_method, t_path)   # per call, unknown = set()
                    tv = detect_treaty_violation(treaty_fields, set(), cons_fields)
                    if tv.get("violation") and tv.get("consumer_undeclared"):
                        out["drift"].append({
                            "contract_id": contract.id,
                            "side": "consumer",
                            "party_key": party_stable_key(cons),
                            "reason": "field_drift",
                            "treaty_endpoint": (t_method, t_path),
                            "treaty_fields": sorted(treaty_fields),
                            "consumer_undeclared": tv.get("consumer_undeclared"),
                            "directive": treaty_repair_directive(tv),
                        })
            except Exception as _e:
                _ts.log_error(out, contract.id, "consumer", cons, t_method, t_path, _e)
    from v2.contracts.repo_evidence import discharge_unknown_rows  # noqa: PLC0415
    return discharge_unknown_rows(out, contracts, todo_diffs, todo_projects, party_full_files)


async def run_finalize_enforce_repair(
    *,
    tenant_id: str,
    contracts: list[dict] | None,
    todo_diffs: dict | None,
    todo_projects: dict | None,
    re_execute,
    re_verify=None,
    max_attempts: int = 2,
    spec_id: str = "",
    workspace_id: str = "",
    party_full_files: dict | None = None,
    p2=None,
) -> dict:
    """The GUARANTEE (STEP C): verify both sides of every cross-project HTTP
    endpoint against the frozen treaty and, on drift, INTERNALLY RE-EXECUTE the
    drifted todo (up to `max_attempts`) with a hard conform directive, re-
    verifying after each pass. REPAIR > BLOCK, I3 (a block = internal re-run of
    the wrong step, never a customer error).

    Injected callbacks make this unit-testable with no pipeline:
      * `re_execute(party_key, directive, contracts, todo_diffs, todo_projects)`
        → coroutine returning UPDATED todo_diffs (the re-run's fresh diff for
        that party) or None. It re-runs ONE todo's executor with the directive.
      * `re_verify(...)` → the pure two-sided verifier; defaults to
        `verify_endpoints_against_treaty`. Injectable for tests.

    Returns {"attempted", "repaired", "resolved": bool, "residual": [...],
    "honest_note": str}. NEVER raises, NEVER blocks (I1): when the repair budget
    is exhausted with residual drift, `resolved=False` and `honest_note` carries
    a truthful, non-blocking customer-facing line — the customer is never shown
    a contract rejection; the worst case is "couldn't fully verify"."""
    verify = re_verify or functools.partial(
        verify_endpoints_against_treaty, workspace_id=workspace_id)
    diffs = dict(todo_diffs or {})
    # Full current file content per party (path→source), read from the workspace
    # by the caller. Lets the verifier resolve a C# class-level `[Route]` prefix
    # that sits outside the changed hunk (the #1 false-`unverifiable` cause).
    # NOTE: this snapshot is taken ONCE and reused at the post-repair re-verify;
    # 100% of the observed prod bleed is on the INITIAL verify (fresh snapshot),
    # and a stale snapshot at re-verify only costs at most one extra bounded
    # re-run before the same residual/honest-note terminal state — never a wrong
    # ship. Accepted for the urgent fix; refresh-per-attempt is a fast-follow.
    _ff = party_full_files or None
    result = {"attempted": 0, "repaired": [], "resolved": True,
              "residual": [], "honest_note": "", "evidence": []}
    try:
        res = verify(tenant_id=tenant_id, contracts=contracts,
                     todo_diffs=diffs, todo_projects=todo_projects,
                     party_full_files=_ff)
    except Exception as _e:
        _reg_log().warning(
            "xspec enforce: initial treaty verify failed for %s: %s — FAIL CLOSED",
            (spec_id or "?")[:14], _e)
        result["resolved"] = False
        result["residual"] = [{"reason": "enforce_crashed", "contract_id": "",
                               "error": str(_e)[:200]}]
        return result
    # F4: the finalize gate's PROVEN P2 findings (wrong_service, request body...) join the
    # drift set with their directive; `p2(diffs)` re-proves them on every re-verify (v2/contracts/p2_repair.py).
    drift = list(res.get("drift") or []) + (list(p2(diffs, True) or []) if p2 else [])
    if not drift:
        return result

    def _party_state(drift_rows: list) -> dict:
        """{party_key: [(contract_id, emitted_endpoint), ...]} — the AST-proven
        state of each drifted party, for before/after evidence."""
        st: dict = {}
        for d in drift_rows:
            k = d.get("party_key") or ""
            if k:
                st.setdefault(k, []).append(
                    (d.get("contract_id"), d.get("emitted_endpoint"),
                     d.get("reason")))
        return st

    # A party whose repair re-run produces NOTHING (ok=False → workspace reset →
    # empty diff, or an exception) is given up after ONE attempt — never reburned.
    # 2026-09-13 (spec_b1ea9dae/afeb2015 runaway): the empty re-run left the party
    # in `drift`, so the loop re-ran the same full ~40-round executor pass every
    # attempt, producing nothing each time = the "🔄 Revising" churn + LLM runaway.
    # (A party that DID produce a diff but still drifts keeps its escalating retries.)
    _unproductive: set = set()
    attempt = 0
    while drift and attempt < max_attempts:
        attempt += 1
        before_state = _party_state(drift)
        # One re-execution per drifted party this pass (a party may have both a
        # producer + consumer drift; the directive concatenates them).
        #
        # P1.5 (2026-07-22): NEVER re-execute an UNVERIFIABLE row. An
        # unverifiable route (a genuinely dynamic/computed path the extractor
        # can't resolve — after P1.3's constant resolver, what's left is truly
        # dynamic) cannot be repaired by re-running the agent: the route is
        # still unresolved on the next pass, so it burns the full ESCALATING
        # repair budget every time and its `_endpoint_conform_directive` would
        # wrongly push the code to hardcode a literal path. Skip it here — it
        # stays in `drift` → residual → the honest note / RED status
        # (fail-closed), just never wastes an (escalating-model) re-execution.
        #
        # NARROWED 2026-08-18 (spec_4092b8c4): a NO-FACTS unverifiable row
        # (`no_facts=True` — the party changed code but emitted NO extractable
        # endpoint at all) is NOT the dynamic-route case: it includes the party
        # that genuinely never built the treaty endpoint (v1API shipped a
        # migration + service edit, no route; the consumer calls a route that
        # doesn't exist → repaired 0 / residual 2 while the drift was entirely
        # repairable). A no-facts row IS re-executed with the missing-endpoint
        # conform directive; only dynamic-route unverifiables keep the P1.5
        # skip. Fail-closed intact: a re-executed row is only marked repaired
        # when the RE-VERIFY extracts a conforming endpoint and the row drops
        # out of the drift set — otherwise it stays residual → RED.
        _skipped_unverifiable = 0
        _skipped_unproductive = 0
        by_party: dict = {}
        for d in drift:
            if not _repairable(d):   # tri-state: ONLY proven drift is re-executed
                _skipped_unverifiable += 1
                continue
            key = d.get("party_key") or ""
            if not key:
                continue
            if key in _unproductive:  # a prior pass re-ran it and it produced nothing
                _skipped_unproductive += 1
                continue
            by_party.setdefault(key, []).append(d)
        if _skipped_unverifiable:
            _reg_log().info(
                "xspec enforce: skipped %s unverifiable row(s) from repair "
                "(dynamic routes can't be re-executed into conformance)",
                _skipped_unverifiable)
        if _skipped_unproductive:
            _reg_log().info("xspec enforce: skipped %s party(ies) whose prior "
                            "repair re-run produced no diff (no reburn)",
                            _skipped_unproductive)
        if not by_party:
            break
        result["attempted"] = attempt   # only a pass that re-executes something counts
        re_executed: set = set()
        for party_key, party_drift in by_party.items():
            directive = "\n\n".join(
                str(d.get("directive") or "") for d in party_drift
                if d.get("directive"))
            try:
                new_diffs = await re_execute(
                    party_key=party_key, directive=directive,
                    contracts=contracts, todo_diffs=diffs,
                    todo_projects=todo_projects)
            except Exception as _e:
                _reg_log().warning(
                    "xspec enforce: re-execute of %s failed (non-fatal): %s",
                    party_key, _e)
                new_diffs = None
            if isinstance(new_diffs, dict) and new_diffs:
                diffs = new_diffs
                re_executed.add(party_key)
            else:
                # produced nothing (ok=False reset / exception) → give up, no reburn
                _unproductive.add(party_key)
        # ── RE-VERIFY from the AST (risk #6) — the agent's "success" report is
        # NOT proof. Only a party that DROPS OUT of the re-extracted drift set
        # is marked repaired; evidence carries the before→after route so the
        # fix is auditable (not "the agent said done").
        try:
            res = verify(tenant_id=tenant_id, contracts=contracts,
                         todo_diffs=diffs, todo_projects=todo_projects,
                         party_full_files=_ff)
            drift = list(res.get("drift") or []) + (list(p2(diffs) or []) if p2 else [])
        except Exception as _e:
            _reg_log().warning(
                "xspec enforce: re-verify failed (non-fatal) for %s: %s",
                (spec_id or "?")[:14], _e)
            break
        after_state = _party_state(drift)
        for party_key in re_executed:
            if party_key not in after_state:  # verified: no longer drifting
                if party_key not in result["repaired"]:
                    result["repaired"].append(party_key)
                for (cid, before_ep, reason) in before_state.get(party_key, []):
                    result.setdefault("evidence", []).append({
                        "party_key": party_key, "contract_id": cid,
                        "reason": reason, "before": before_ep,
                        "after": "conforms", "verified": True,
                        "attempt": attempt,
                    })

    if drift:
        result["resolved"] = False
        # P2 rows stay on the card through the finalize-gate catches (no double listing); kept apart for receipts.
        from v2.contracts.p2_repair import split_residual as _split_p2  # noqa: PLC0415
        result["residual"], result["p2_residual"] = _split_p2(drift)
        # I1: no customer-facing block. An honest note only (pure helper).
        result["honest_note"] = drift_honest_note(drift)
        _reg_log().warning(
            "xspec enforce: repair budget exhausted for %s — %s residual drift "
            "row(s) after %s attempt(s) (NON-BLOCKING, honest note surfaced)",
            (spec_id or "?")[:14], len(drift), attempt)
    elif result["repaired"]:
        _reg_log().info(
            "xspec enforce: REPAIRED %s drifted party(ies) for %s in %s "
            "attempt(s) — both sides now conform to the treaty",
            len(set(result["repaired"])), (spec_id or "?")[:14], attempt)
    # The FINAL diffs (repaired parties re-stamped) — the pipeline re-runs the
    # finalize gate on these so a repaired spec is judged on what it shipped.
    result["diffs"] = diffs
    return result


def find_consumers_of_contract(tenant_id: str, contract_id: str) -> list[dict]:
    """Every registered row for a contract id (across specs) — the dependency
    view: who has depended on this contract. Best-effort; never raises."""
    cid = (contract_id or "").strip()
    if not cid:
        return []
    try:
        import db  # noqa: PLC0415
        with db.get_cursor() as cur:
            cur.execute(
                """
                SELECT spec_id, method, path, consumers, response_fields,
                       schema_hash, updated_at
                FROM contract_registry
                WHERE tenant_id = %s AND contract_id = %s
                ORDER BY updated_at DESC
                """,
                (tenant_id or "", cid),
            )
            return [dict(row) for row in (cur.fetchall() or [])]
    except Exception:
        return []
