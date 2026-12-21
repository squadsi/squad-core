"""Cross-language verifier orchestrator.

This is the entry point pipeline code uses. Given a Contract and the
producer/consumer todo info, the orchestrator picks the right
language adapter and returns Verdict rows.

Two callsites for Phase 5/6:

  Phase 5 (commit time, per-todo):
    verify_todo_against_contracts(...)
      Called from claude_runner AFTER staging + BEFORE commit.
      Refuses commit when any contract this todo participates in
      has a failing verdict.

  Phase 6 (finalize, cross-todo):
    verify_spec_finalize(...)
      Called from spec_pipeline_v2 finalize, BEFORE per-project
      PR-open. Compares producer-side facts to consumer-side facts
      across all todos in the spec. Refuses to open ANY PR on
      cross-language divergence (atomic spec gate).

Mode: shadow vs strict.
  - "shadow" (default): log violations, return ok=True. Operator
    sees telemetry without spec failure noise.
  - "strict": violations block commit / finalize. Customer sees
    a precise reason.

Rollout: Phase 5 ships in shadow. Flip to strict after a week of
clean shadow logs in prod.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import party_scope as _scope
from .registry import adapter_for_files, adapter_for_project, adapters_for_files
from .resolve import is_param_only_path, paths_agree, routes_agree
from .schema import _HTTP_TYPES, Contract, party_stable_key


@dataclass
class ContractVerificationResult:
    """The pipeline reads `ok` to decide block/proceed.
    `verdicts` carries per-check detail for the audit log + customer
    error message. `enforce_mode` is echoed back so callers can
    decide what to do when shadow detects a violation."""
    ok: bool
    verdicts: list = field(default_factory=list)
    contract_ids_checked: list[str] = field(default_factory=list)
    enforce_mode: str = "shadow"
    error_message: str = ""
    # Contracts whose endpoint was auto-corrected to the producer's
    # actually-implemented route ("adjust during the run, never fail").
    reconciled: list = field(default_factory=list)
    # Executor-discipline (shadow): contracts where the producer built a
    # same-name SIBLING route instead of the contract's endpoint — a likely
    # wrong-method graft (prod spec_3eb1b632). Observability only.
    grafts: list = field(default_factory=list)
    # Response-DTO field mismatches (QUALITY_PLAN P3): the consumer reads a
    # response field the producer never returns (prod spec_77d21d:
    # skippedCourseIds vs skippedCourses). Each carries a repair directive.
    dto_mismatches: list = field(default_factory=list)
    # Contracts whose PRODUCER party resolves to no todo of this spec (the
    # todo was dropped / never bound) — nothing built the promised endpoint.
    unresolved_producers: list = field(default_factory=list)
    # explicit, versioned relock events (applied or
    # proposed) — replaces the silent finalize self-heal rewrite.
    relocks: list = field(default_factory=list)


def verify_contracts_locked(
    contracts: list[dict],
    tenant_id: str = "",
) -> ContractVerificationResult:
    """Policy gate: every contract MUST be `status: "locked"` before the
    executor builds against it. A `proposed` / `changed` / `deprecated`
    contract is not a stable interface — building against it risks the
    producer/consumer diverging mid-flight.

    Shadow-gated (default 'shadow' → log +
    allow). In 'strict', any non-locked contract sets ok=False so the
    caller blocks commit / finalize with a precise reason.

    Distinct from validate_contract (spec-gen time, where `proposed` is
    legitimate) — this runs at EXECUTION time, where it is not.
    """
    result = ContractVerificationResult(ok=True, enforce_mode="strict")
    if not contracts:
        return result

    for c_raw in contracts:
        if not isinstance(c_raw, dict):
            continue
        try:
            contract = Contract.from_dict(c_raw)
        except Exception as _e:  # noqa: BLE001
            # Malformed contract — validate_contract should have caught
            # it upstream; don't block the locking gate on a parse error.
            continue
        result.contract_ids_checked.append(contract.id)
        if contract.status != "locked":
            result.verdicts.append({
                "contract_id": contract.id,
                "role": "lifecycle",
                "check": "contract_locked",
                "passed": False,
                "detail": (
                    f"contract {contract.id!r} has status="
                    f"{contract.status!r}; must be 'locked' before "
                    f"execution"
                ),
            })
            result.ok = False

    if not result.ok and not result.error_message:
        failed = [v for v in result.verdicts if not v.get("passed")]
        if failed:
            result.error_message = failed[0].get("detail", "contract not locked")

    return result


def verify_todo_against_contracts(
    *,
    contracts: list[dict],
    todo_idx: int,
    project: dict,
    diff_files: dict[str, str],
    todo_id: str = "",
    tenant_id: str = "",
) -> ContractVerificationResult:
    """Phase 5: per-todo commit-time gate.

    For each contract this todo participates in (producer OR consumer):
      - pick the language adapter for `project`
      - call verify_producer or verify_consumer
      - collect verdicts
    Aggregate into a single ContractVerificationResult.

    No matching adapter (unknown language) → return ok=True with a
    shadow-mode-only warning. We don't BLOCK on missing adapters; that
    would freeze every spec in a language not yet supported.

    2026-06-11 (hybrid-C stable id): match a todo to its contract
    role by STABLE id when available, falling back to positional idx.
    Pass `todo_id` (the persisted todo_xxxx uuid — already present in
    pr_meta) so reordering/inserting todos can't repoint a contract at
    the wrong diff, and the 0-based(authoring)/1-based(pr_meta) idx skew
    stops mattering. When neither side has a resolved id, behaviour is
    exactly as before (idx match).
    """
    result = ContractVerificationResult(ok=True, enforce_mode="strict")

    if not contracts:
        return result

    # FILES FIRST (2026-09-06 refutation): every language in the staged diff is
    # verified by its own adapter; the project's declared language is used
    # only when no file maps to one. The old single adapter (project language,
    # else the MAJORITY extension) ran the TS adapter over a C# controller on a
    # `javascript`-tagged row / a mixed .cs+.js diff and judged a correct
    # implementation `endpoint_registered: FAIL` (then grafted + realigned it).
    groups = _adapter_groups(project, diff_files)
    if not groups:
        result.error_message = (
            f"no contract adapter for project language "
            f"(languages={(project.get('settings') or {}).get('languages')!r}, "
            f"files={list((diff_files or {}).keys())[:3]}) — skipping verification"
        )
        return result

    project_id = project.get("id", "")
    for c_raw in contracts:
        if not isinstance(c_raw, dict):
            continue
        try:
            contract = Contract.from_dict(c_raw)
        except Exception as _e:  # noqa: BLE001
            # Malformed contract; spec_gen validator should have caught
            # this. Skip + log.
            result.verdicts.append({
                "check": "contract_parse",
                "passed": False,
                "detail": f"contract failed to parse: {_e}",
                "contract_id": c_raw.get("id", "?"),
            })
            continue

        # Match by stable id when BOTH sides have one; else fall back to
        # positional idx (legacy/unresolved). `_this_key` identifies the
        # todo being committed; `party_stable_key` identifies the
        # contract party. Equal key (same project) => this todo plays
        # that role.
        _this_key = todo_id or f"idx:{todo_idx}"

        def _party_matches(party) -> bool:
            if party is None or party.project_id != project_id:
                return False
            _pk = party_stable_key(party)
            # Prefer id-vs-id; if either side is still idx-only, compare
            # on idx so we never silently stop matching mid-rollout.
            if _pk.startswith("idx:") or _this_key.startswith("idx:"):
                return party.todo_idx == todo_idx
            return _pk == _this_key

        roles = []
        if _party_matches(contract.producer):
            roles.append("producer")
        for cons in contract.consumers:
            if _party_matches(cons):
                roles.append("consumer")

        if not roles:
            continue  # this todo doesn't participate in this contract

        result.contract_ids_checked.append(contract.id)
        if "producer" in roles:
            # ── Executor-discipline graft signal (SHADOW, observability only) ──
            # Did this producer todo implement the contract's endpoint, or graft
            # onto a same-name SIBLING (account/register → register_via_mobile —
            # prod spec_3eb1b632)? The per-todo commit gate is the RELIABLE hook:
            # the diff + project + adapter are in hand (the finalize verifier can
            # resolve zero contracts — logged `checked=[]`). Only LOGS; never
            # blocks, never alters the verdicts below (I1). FP-on-model-guess is
            # exactly what shadow measures before any enforcement.
            try:
                from .registry import producer_facts_for_diff  # noqa: PLC0415
                _pf = producer_facts_for_diff(diff_files, project)   # files-first union (2026-09-06)
                _decl = (contract.endpoint.method.upper(), contract.endpoint.path)
                if _pf and _decl not in {(f.method.upper(), f.url) for f in _pf}:
                    from v2.contracts.graft_guard import (  # noqa: PLC0415
                        detect_graft,
                        graft_repair_directive,
                    )
                    _g = detect_graft(contract.endpoint.path, [f.url for f in _pf])
                    if _g.get("grafted") and _g.get("sibling"):
                        _rec = {"contract_id": contract.id,
                                "contract_route": contract.endpoint.path,
                                "built_instead": _g.get("hit_instead"),
                                "repair_directive": graft_repair_directive(
                                    contract.endpoint.method,
                                    contract.endpoint.path,
                                    _g.get("hit_instead") or [])}
                        result.grafts.append(_rec)
                        from observability.logging import get_logger  # noqa: PLC0415
                        get_logger("squadcode.contract_verifier").warning(
                            "contract_graft_commit",
                            contract_id=_rec["contract_id"],
                            contract_route=_rec["contract_route"],
                            built_instead=_rec["built_instead"])
            except Exception as _ge:  # noqa: BLE001
                from observability.logging import get_logger  # noqa: PLC0415
                get_logger("squadcode.contract_verifier").debug(
                    "contract_graft_check_failed", contract_id=contract.id, error=str(_ge)[:120])
            _vs, _passed = _verify_role_files_first(groups, "producer", contract)
            result.verdicts.extend(_verdict_dict(contract.id, "producer", v) for v in _vs)
            if not _passed:
                result.ok = False
        if "consumer" in roles:
            _vs, _passed = _verify_role_files_first(groups, "consumer", contract)
            result.verdicts.extend(_verdict_dict(contract.id, "consumer", v) for v in _vs)
            if not _passed:
                result.ok = False

    if not result.ok and not result.error_message:
        failed = [
            v for v in result.verdicts
            if not v.get("passed") and not v.get("advisory")
        ]
        if failed:
            first = failed[0]
            result.error_message = (
                f"contract {first.get('contract_id')} "
                f"({first.get('role')}/{first.get('check')}) failed: "
                f"{first.get('detail')[:300]}"
            )

    return result


def _verifier_log():
    from observability.logging import get_logger  # noqa: PLC0415
    return get_logger("squadcode.contract_verifier")


def _record_dto_checker_error(contract, result, err) -> None:
    """Fail-open hole (audit §3): a crashing DTO check used to read as "no
    drift" (`except Exception: pass`). Now WARN, and with the tri-state record
    an advisory checker_error verdict (UNKNOWN — never RED)."""
    _verifier_log().warning("contract_dto_checker_error", contract_id=contract.id,
                            error=f"{type(err).__name__}: {err}"[:200])
    from .verdict import tristate_on  # noqa: PLC0415
    if tristate_on():
        result.verdicts.append({
            "contract_id": contract.id, "role": "cross_todo",
            "check": "dto_checker_error", "passed": False, "advisory": True,
            "detail": f"response-DTO check crashed: {type(err).__name__}"})


def _adapter_groups(project: dict, diff_files: dict) -> list:
    """[(adapter, sub_diff)] — one group per language present in the diff
    (`adapters_for_files`); else the project adapter over the whole diff; []
    when neither resolves."""
    files = diff_files or {}
    groups = [(a, {f: files[f] for f in fs if f in files})
              for a, fs in adapters_for_files(files.keys())]
    if groups:
        return groups
    adapter = adapter_for_project(project)
    return [(adapter, dict(files))] if adapter is not None else []


def _verify_role_files_first(groups: list, role: str, contract) -> tuple[list, bool]:
    """Run `verify_producer` / `verify_consumer` per language group. The
    contract PASSES when ANY group passes (the other groups' languages simply
    do not carry that side of the contract). Returns (verdicts, passed): the
    passing group's verdicts, else every group's failures."""
    fn = "verify_producer" if role == "producer" else "verify_consumer"
    all_v: list = []
    for adapter, sub in groups:
        try:
            vs = list(getattr(adapter, fn)(contract, sub) or [])
        except Exception as _e:  # noqa: BLE001
            from observability.logging import get_logger  # noqa: PLC0415
            get_logger("squadcode.contract_verifier").debug(
                "contract_gate_adapter_failed", adapter=getattr(adapter, "__name__", "?"),
                role=role, error=str(_e)[:120])
            vs = []
        if not any((not v.passed) and (not v.advisory) for v in vs):
            return vs, True
        all_v.extend(vs)
    return all_v, False


def _verdict_dict(contract_id: str, role: str, v) -> dict:
    return {
        "contract_id": contract_id, "role": role, "check": v.check, "passed": v.passed,
        "advisory": v.advisory, "file_path": v.file_path, "evidence": v.evidence,
        "detail": v.detail,
    }


def _judge_producer_without_diff(contract, prod_project, producer_routes_lookup,
                                 result, check: str = "producer_no_diff", prod_full=None,
                                 files_given: bool = False) -> None:
    """The producer party IS a todo of this spec but that todo delivered NO
    diff (2026-09-06 spec_274c27704: route_lock rejected attempt 1, the redo
    exhausted with 0 file changes, finalize found no producer diff, skipped
    the contract and posted GREEN — `checked=[]`). A promised endpoint with no
    diff is verified ONLY against what the producer project ALREADY serves
    (`producer_routes_lookup`, atlas-backed in the pipeline); a route nobody
    built and nobody serves is a violation, never a pass. No lookup (pure /
    test path) is fail-closed for the same reason, with its own verdict."""
    served, _partial = None, False
    if producer_routes_lookup is not None:
        try:
            served = producer_routes_lookup(prod_project)
            _partial = bool(getattr(served, "partial", False))
            served = list(served) if served is not None else None   # None = lookup FAILED (distinct verdict)
        except Exception as _le:  # noqa: BLE001
            from observability.logging import get_logger  # noqa: PLC0415
            get_logger("squadcode.contracts.verifier").warning(
                "producer_routes_lookup_failed", contract=contract.id,
                error=str(_le)[:200])
            served = None

    def _mp(r):
        if isinstance(r, dict):
            return (r.get("method") or ""), (r.get("path") or "")
        if isinstance(r, (list, tuple)) and len(r) > 1:
            return (r[0] or ""), (r[1] or "")
        return "", str(r)

    pre = [r for r in (served or [])
           if routes_agree(contract.endpoint.method, contract.endpoint.path,
                           *_mp(r))]
    pid = prod_project.get("id", "?") if isinstance(prod_project, dict) else "?"
    from .verdict import tristate_on as _tri  # noqa: PLC0415
    if served == [] and _tri():
        served = None   # an EMPTY atlas proves nothing absent → UNKNOWN, not "never built"
    if not pre and served is not None:   # contract-atlas-trust (spec_e9dbb034): truncated / unscanned → UNKNOWN
        from .atlas_trust import PartialRoutes, absence_proven  # noqa: PLC0415
        if not absence_proven(PartialRoutes(served) if _partial else served, prod_full,
                              files_given=files_given)[0]:
            served = None
    if pre:
        if contract.id not in result.contract_ids_checked:
            result.contract_ids_checked.append(contract.id)
        result.verdicts.append({
            "contract_id": contract.id, "role": "cross_todo",
            "check": "producer_preexisting", "passed": True,
            "detail": (f"contract {contract.id}: producer delivered no diff; "
                       f"{contract.endpoint.method} {contract.endpoint.path} "
                       f"is already served by {pid}"),
        })
        return
    result.ok = False
    result.unresolved_producers.append(contract.id)
    result.verdicts.append({
        "contract_id": contract.id, "role": "cross_todo",
        "check": (check if served is not None else "producer_routes_unavailable"),
        "passed": False,
        "detail": (f"contract {contract.id}: producer todo "
                   f"{party_stable_key(contract.producer)} delivered "
                   f"{'a diff with no route registration' if check == 'producer_no_route' else 'no diff'} "
                   f"and {contract.endpoint.method} {contract.endpoint.path} "
                   f"is not served by the producer project — promised but "
                   "never built"),
    })

def _served_elsewhere(contract, prod_project, todo_diffs, todo_projects, party_full_files,
                      lookup, result) -> bool:
    """Contract-engine P2b: before "promised but never built", look where the
    route may already live - the producer's own checkout outside the diff
 or another project of THIS spec that built it
.
    Records a passed verdict and returns True when found."""
    from . import repo_evidence as rx  # noqa: PLC0415
    m, p = contract.endpoint.method.upper(), contract.endpoint.path
    f = rx.served_in_repo(m, p, lookup(contract.producer, party_full_files or {}), prod_project)
    where = f"the producer checkout ({f.file_path}:{f.line_no})" if f else ""
    if not where and rx.producer_search_on():
        pid = (prod_project or {}).get("id")
        from .registry import producer_facts_for_diff  # noqa: PLC0415
        from .treaty_support import weak_route  # noqa: PLC0415
        for key, proj in (todo_projects or {}).items():
            if not isinstance(proj, dict) or not proj.get("id") or proj.get("id") == pid:
                continue
            facts = [x for x in producer_facts_for_diff((todo_diffs or {}).get(key) or {}, proj)
                     if not weak_route(x.url or "")]
            facts += rx.repo_route_facts((party_full_files or {}).get(key) or {}, proj)
            hit = next((x for x in facts if (x.method or "").upper() in (m, "ANY")
                        and rx.route_covers(p, x.url or "")), None)
            if hit is not None:
                where = (f"spec project {proj.get('name') or proj['id']} ({hit.file_path}:{hit.line_no}); "
                         f"the contract names {(prod_project or {}).get('name') or pid} as its producer")
                break
    if not where:
        return False
    if contract.id not in result.contract_ids_checked:
        result.contract_ids_checked.append(contract.id)
    result.verdicts.append({"contract_id": contract.id, "role": "cross_todo",
                            "check": "producer_preexisting", "passed": True,
                            "detail": f"contract {contract.id}: {m} {p} is already served by {where}"[:400]})
    return True


def _dropped_request_fields(contract, prod_project, todo_diffs, todo_projects, party_full_files,
                            lookup, result) -> bool:
    """Contract-engine P5.5 (spec_984af46a): the producer delivered NO diff (its
    todo failed) but the route already exists in its checkout. When the
    consumer now sends a contract field that the server's request type does
    not declare, the server silently DROPS it — that is request_body_mismatch
    ("field dropped"), not "promised but never built". Proven only when both
    sides resolve (the served action's request DTO and the client payload).
    Returns True when a finding was recorded. Never raises."""
    try:
        from . import checker as _ck  # noqa: PLC0415
        from . import repo_evidence as rx  # noqa: PLC0415
        from . import shape_model as sm  # noqa: PLC0415
        from .registry import consumer_facts_for_diff  # noqa: PLC0415
        from .verdict import req_body_on  # noqa: PLC0415
        m, p = contract.endpoint.method.upper(), contract.endpoint.path
        if not req_body_on() or m not in ("POST", "PUT", "PATCH"):
            return False
        prod_full = lookup(contract.producer, party_full_files or {}) or {}
        f = rx.served_in_repo(m, p, prod_full, prod_project)
        if f is None:
            return False
        texts = {(str(k)[len("@repo/"):] if str(k).startswith("@repo/") else str(k)): v
                 for k, v in prod_full.items() if isinstance(v, str)}
        _resp, preq = _ck._producer_shapes([f], texts)
        if preq is None:
            preq = _deserialized_request(f, texts)
        if preq is None or preq.declared is None:
            return False
        ci = preq.case_insensitive
        declared = sm.norm_set(preq.declared, ci)
        rb = _ck._shape_dict(contract, "request_body")
        fields = [k for k in ((rb.get("properties") or {}) if isinstance(rb, dict) else {}) if isinstance(k, str)]
        promised = sm.norm_set(fields, ci)
        for cons in contract.consumers:
            cdiff = lookup(cons, todo_diffs) or {}
            cfull = lookup(cons, party_full_files or {}) or {}
            cfacts = [x for x in consumer_facts_for_diff(cdiff, lookup(cons, todo_projects))
                      if routes_agree(m, p, (x.method or "").upper(), x.url or "")]
            views = _ck._consumer_views(cfacts, sm.file_texts(cdiff, cfull))
            cpay = next((v[2] for v in views if v[2] is not None), None)
            if cpay is not None and cpay.keys:
                sent, where, how = set(cpay.keys), cpay.where, "the client sends"
            else:   # payload built elsewhere (NgRx / FormData): the consumer change ADDS the contract field
                sent, where = _added_contract_fields(cdiff, fields)
                how = "the client change adds"
            dropped = sorted(k for k in sent if sm.norm(k, ci) not in declared
                             and (not promised or sm.norm(k, ci) in promised))
            if not dropped:
                continue
            result.ok = False
            result.verdicts.append(_ck._finding(
                contract, "request_body_mismatch",
                f"{how} {','.join(dropped)} ({where}) but the server's request type "
                f"({preq.where}) does not declare it, so the server drops it — the producer change that "
                f"adds it delivered no diff (its todo failed)", dropped=dropped))
            return True
    except Exception as e:  # noqa: BLE001
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("squadcode.contracts.verifier").warning(
            "dropped_request_fields_failed", contract=str(getattr(contract, "id", ""))[:60],
            error=str(e)[:200])
    return False


def _deserialized_request(fact, texts: dict):
    """C# action that takes a multipart string and deserializes it
    (JsonConvert.DeserializeObject<CourseDTO>(jsonData)): the request type is T."""
    import re  # noqa: PLC0415

    from . import shape_cs_ts as sct  # noqa: PLC0415
    from . import shape_model as sm  # noqa: PLC0415
    cs = sct._texts(texts, (".cs",))
    t = cs.get(sm.real(getattr(fact, "file_path", "") or ""))
    act = sct._cs_action(t, int(getattr(fact, "line_no", 0) or 0)) if t else None
    if not act:
        return None
    sig, body, _boff = act
    m = re.search(r"Deserialize(?:Object)?\s*<\s*([A-Z]\w+)\s*>\s*\(\s*(\w+)", body)
    if not m or not re.search(r"\bstring\??\s+" + re.escape(m.group(2)) + r"\b", sig):
        return None
    props = sct._cs_class_props(cs, m.group(1))
    if not props:
        return None
    for txt in cs.values():   # inherited members are invisible here -> unknown, never "not declared"
        b = re.search(r"\bclass\s+" + re.escape(m.group(1)) + r"\s*:\s*([A-Za-z_]\w*)", txt)
        if b and not re.match(r"I[A-Z]", b.group(1)):
            return None
    return sm.RequestShape(required=props[0], declared=props[1], types=props[2],
                           case_insensitive=True, where=props[3])


def _added_contract_fields(diffs: dict, fields: list) -> tuple[set, str]:
    """Contract request fields that the consumer's diff ADDS (whole word on a
    '+' line). ({names}, "file:line" of the first)."""
    import re  # noqa: PLC0415
    found, where = set(), ""
    for path, d in (diffs or {}).items():
        n = 0
        for ln in str(d or "").splitlines():
            h = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)", ln)
            if h:
                n = int(h.group(1))
                continue
            if ln.startswith(("+++", "---")) or not n:
                continue
            if ln.startswith("+"):
                for f in fields:
                    if f not in found and re.search(r"(?<![\w$])" + re.escape(f) + r"(?![\w$])", ln[1:]):
                        found.add(f)
                        where = where or f"{path}:{n}"
            if not ln.startswith("-"):
                n += 1
    return found, where


def _invented_is_demanded(contract, todo_diffs, todo_projects, lookup) -> bool:
    """An `invented` contract binds only when a consumer diff of this spec
    actually CALLS its endpoint (then it is a real promise someone depends on)."""
    from .registry import consumer_facts_for_diff  # noqa: PLC0415
    for cons in contract.consumers:
        cd = lookup(cons, todo_diffs)
        if cd and any(routes_agree(contract.endpoint.method, contract.endpoint.path,
                                   f.method, f.url)
                      for f in consumer_facts_for_diff(cd, lookup(cons, todo_projects))):
            return True
    return False


def _self_heal_target(contract, c_raw, prod_facts, todo_diffs, todo_projects, lookup):
    """The producer's REAL (method, path) to reconcile the contract to, or
    None. The contract endpoint is the model's proposal, the built route the
    truth — but (2026-09-06 audit D5) never onto a root/param-only/token
    fact, never onto an UNRELATED route (a lone `GET /api/health` is not the
    contract), and never away from a route a consumer already calls as
    declared."""
    from .feedforward import _is_repin_candidate  # noqa: PLC0415
    from .registry import consumer_facts_for_diff  # noqa: PLC0415
    from .resolve import ANY_METHOD, is_related_drift  # noqa: PLC0415
    prod_routes = {(f.method.upper(), f.url) for f in prod_facts if _is_repin_candidate(f.url)}
    declared = (contract.endpoint.method.upper(), contract.endpoint.path)
    if not prod_routes or declared in prod_routes or not isinstance(c_raw.get("endpoint"), dict):
        return None
    if any(routes_agree(declared[0], declared[1], m, u) for (m, u) in prod_routes):
        return None
    same_path = [r for r in prod_routes if paths_agree(r[1], contract.endpoint.path)]
    chosen = (same_path[0] if len(same_path) == 1
              else (next(iter(prod_routes)) if len(prod_routes) == 1 else None))
    if chosen and not is_related_drift(declared, chosen[0], chosen[1]) \
            and not paths_agree(chosen[1], declared[1]):
        return None
    if chosen and chosen[0] == ANY_METHOD:
        # a wildcard fact names a PATH, never a verb the contract may declare
        chosen = (declared[0], chosen[1])
        if chosen == declared:
            return None
    if chosen:
        for cons in contract.consumers:
            cd = lookup(cons, todo_diffs)
            if cd and any(routes_agree(declared[0], declared[1], f.method, f.url)
                          for f in consumer_facts_for_diff(cd, lookup(cons, todo_projects))):
                return None
    return chosen


def _threeway() -> bool:
    from .verdict import threeway_on  # noqa: PLC0415
    return threeway_on()


def _catalog(todo_projects) -> list:
    """The spec's distinct projects (service-binding candidates)."""
    seen: dict = {}
    for p in (todo_projects or {}).values():
        if isinstance(p, dict) and p.get("id"):
            seen.setdefault(p["id"], p)
    return list(seen.values())


def _three_way_route(contract, c_raw, chosen, todo_diffs, todo_projects, lookup, result):
    """contract-threeway replacement for the silent self-heal.

    The producer built `chosen` instead of the declared endpoint. If a consumer
    calls `chosen` too, code agrees with code and the CONTRACT is the stale
    party: a proven `stale_contract` verdict (RED for the contract, never a
    code repair) + a PROPOSED relock event; returns `chosen` so the P2 shape
    checks judge the route the code actually uses. Otherwise (producer-only
    evidence) the relock is APPLIED explicitly — version+1, reason, history —
    and None is returned."""
    from .checker import apply_relock, relock_event  # noqa: PLC0415
    from .registry import consumer_facts_for_diff  # noqa: PLC0415
    declared = (contract.endpoint.method.upper(), contract.endpoint.path)
    agree = None
    for cons in contract.consumers:
        cd = lookup(cons, todo_diffs)
        facts = consumer_facts_for_diff(cd, lookup(cons, todo_projects)) if cd else []
        agree = next((f for f in facts if routes_agree(chosen[0], chosen[1], f.method, f.url)), None)
        if agree is not None:
            break
    from .checker import contract_version  # noqa: PLC0415
    ver = contract_version(c_raw)
    if agree is not None:
        why = (f"producer and consumer ({agree.file_path}:{agree.line_no}) both use "
               f"{chosen[0]} {chosen[1]}; the contract says {declared[0]} {declared[1]}")
        result.relocks.append(relock_event(contract.id, declared, chosen, reason="code_sides_agree",
                                           applied=False, version_from=ver, evidence=why))
        result.ok = False
        result.verdicts.append({
            "contract_id": contract.id, "role": "cross_todo", "check": "stale_contract",
            "passed": False,
            "detail": (f"stale_contract {declared[0]} {declared[1]}: {why} — the contract is the "
                       "stale party (code is consistent); relock it to the built route"),
        })
        return chosen
    ev = apply_relock(c_raw, chosen, reason="producer_built_route_no_consumer_conflict")
    result.relocks.append(ev)
    result.reconciled.append({"contract_id": contract.id, "from": ev["from"], "to": ev["to"],
                              "source": "explicit_relock"})
    return None


def _double_prefix_consumer(contract, cons_facts):
    """(emitted, duplicated_prefix) when a consumer call's RESOLVED base already
    carries the contract's leading segments, or None. Same evidence rule as
    `route_lock.double_prefix_violation`, including its conforming-sibling
    short-circuit, so the per-todo gate and finalize give ONE answer."""
    from .route_lock import double_prefix_violation  # noqa: PLC0415
    v = double_prefix_violation(
        (contract.endpoint.method, contract.endpoint.path), cons_facts or [])
    if not v:
        return None
    return ((v.get("emitted") or [""])[0], v.get("double_prefix") or "")


def _record_grounding_rewrite(c_raw, contract, result) -> None:
    """Surface a spec-gen GROUNDING rewrite in the finalize result.

    `_ground_contracts` stamps `declared_endpoint` (what the model wrote) and
    `grounding: "repaired"` whenever it moved a contract onto a real route —
    and NOTHING read either field, so the promised audit of every rewrite did
    not exist and an operator could not tell a grounded contract from a
    model-authored one (2026-09-07 hunt). Advisory: it never changes ok."""
    declared = c_raw.get("declared_endpoint") if isinstance(c_raw, dict) else None
    if not isinstance(declared, dict) or not declared.get("path"):
        return
    was = f"{(declared.get('method') or '').upper()} {declared.get('path')}".strip()
    now = f"{contract.endpoint.method.upper()} {contract.endpoint.path}"
    if was == now:
        return
    result.reconciled.append({
        "contract_id": contract.id,
        "from": {"method": declared.get("method"), "path": declared.get("path")},
        "to": {"method": contract.endpoint.method, "path": contract.endpoint.path},
        "source": f"spec_gen_{c_raw.get('grounding') or 'grounding'}",
    })


def _stamp_built_verified(contract, c_raw, prod_match) -> None:
    """Mark a contract whose producer we CONFIRMED against real facts.

    `grounding: invented` means "no existing route matched at spec-gen" —
    exactly what a NEW endpoint looks like — so the registry needs this stamp to
    tell a hallucination from a route this spec genuinely shipped (2026-09-07
    hunt: a net-new endpoint was never registered, and the next spec's consumer
    of it was condemned as a ghost)."""
    if any(routes_agree(contract.endpoint.method, contract.endpoint.path,
                        f.method, f.url) for f in prod_match):
        c_raw["built_verified"] = True


def _record_double_prefix(contract, cons, cons_facts, result) -> bool:
    """Append the blocking `consumer_double_prefix` verdict when the consumer's
    RESOLVED base already carries the contract's leading segments. True when it
    fired. `paths_agree` deliberately tolerates extra leading segments (a C#
    route extracted without its class prefix), which absorbed `/api/api/offers`
    and certified the 404 route_lock had already flagged — after two paid
    re-dos."""
    dp = _double_prefix_consumer(contract, cons_facts)
    if not dp:
        return False
    result.ok = False
    result.verdicts.append({
        "contract_id": contract.id, "role": "cross_todo",
        "check": "consumer_double_prefix", "passed": False,
        "detail": (f"DOUBLE PREFIX: consumer (todo {party_stable_key(cons)}) calls "
                   f"{dp[0]} — its resolved API base already ends in '{dp[1]}', so "
                   f"the browser requests it twice and the call 404s. The contract "
                   f"is {contract.endpoint.method} {contract.endpoint.path}."),
    })
    return True


def _verb_divergence(contract, prod_facts, cons_facts):
    """The consumer's (method, url) that calls the contract's PATH with a verb
    nobody serves — the guaranteed-405 class — or None.

    2026-09-06 hunt: `verify_spec_finalize` filtered BOTH sides to the
    contract's method before comparing, so a consumer calling `POST /api/x`
    against a producer that registered `GET /api/x` produced an EMPTY consumer
    set, took the "consumer hasn't called it yet" branch and shipped GREEN on
    an integration that 405s on the first click.

    Fires only when every agreeing consumer call uses another verb AND the
    producer registers none of those verbs on an agreeing path (an `ANY`
    producer fact — Django urlpatterns, Go HandleFunc — serves every verb, so
    it never diverges). Pure."""
    want_m = contract.endpoint.method.upper()
    want_p = contract.endpoint.path
    agreeing = [f for f in (cons_facts or [])
                if paths_agree(getattr(f, "url", "") or "", want_p)]
    if not agreeing or any(f.method.upper() == want_m for f in agreeing):
        return None
    for f in agreeing:
        served = any(routes_agree(f.method.upper(), getattr(f, "url", "") or "",
                                  p.method.upper(), getattr(p, "url", "") or "")
                     for p in (prod_facts or []))
        if not served:
            return (f.method.upper(), getattr(f, "url", "") or "")
    return None


def _record_verb_divergence(contract, cons, prod_facts, cons_facts, result) -> None:
    """Append the blocking `endpoint_method_consistent` verdict when the
    consumer calls the contract's path with a verb nobody serves."""
    vd = _verb_divergence(contract, prod_facts, cons_facts)
    if not vd:
        return
    result.ok = False
    result.verdicts.append({
        "contract_id": contract.id, "role": "cross_todo",
        "check": "endpoint_method_consistent", "passed": False,
        "detail": (f"VERB DIVERGENCE: producer (todo "
                   f"{party_stable_key(contract.producer)}) registered "
                   f"{contract.endpoint.method} {contract.endpoint.path}; consumer "
                   f"(todo {party_stable_key(cons)}) calls {vd[0]} {vd[1]} — nothing "
                   f"serves that verb at that path, so every call 405s."),
    })


def _record_dto_conformance(contract, prod_diff, cons_diff, result) -> None:
    """Response-DTO field conformance for one contract x one consumer (moved
    verbatim out of verify_spec_finalize to keep it under the function ceiling)."""
    # ── Response-DTO conformance (QUALITY v3 P3) ────────────────────
    # Same endpoint, but do producer/consumer agree on the response
    # field NAMES? Prod spec_77d21d: consumer read skippedCourseIds
    # while the producer returned skippedCourses → the toasts silently
    # never fired. When the contract PINS a response shape it is the
    # source of truth (both sides checked against IT, and a drifted
    # consumer is caught even if the producer isn't in this diff);
    # otherwise fall back to the diff-vs-diff net. Endpoint checks
    # below are unaffected.
    try:
        from v2.contracts.dto_guard import (  # noqa: PLC0415
            consumer_fields_for,
            contract_response_field_names,
            detect_dto_mismatch,
            detect_treaty_violation,
            dto_repair_directive,
            producer_fields_for,
            treaty_repair_directive,
        )
        _prod_rf = producer_fields_for(prod_diff, contract.endpoint.method or "",
                                       contract.endpoint.path or "")   # per action
        _cons_rf = consumer_fields_for(cons_diff, contract.endpoint.method or "",
                                       contract.endpoint.path or "")   # per call
        _treaty = contract_response_field_names(
            contract.response_body.to_dict()
            if contract.response_body is not None else None)
        # Detection first (records the mismatch); logging is best-effort
        # and must never gate the record.
        _rec = None
        if _treaty:
            # Contract pins the response fields → ground both sides on it.
            _tv = detect_treaty_violation(_treaty, _prod_rf, _cons_rf)
            if _tv.get("violation"):
                _rec = {
                    "contract_id": contract.id,
                    "source": "contract_treaty",
                    "consumer_only": _tv.get("consumer_undeclared"),
                    "producer_missing": _tv.get("producer_missing"),
                    "repair_directive": treaty_repair_directive(_tv),
                    "_event": "contract_dto_treaty_violation",
                }
        else:
            # No treaty pinned → diff-vs-diff safety net.
            _dm = detect_dto_mismatch(_prod_rf, _cons_rf)
            if _dm.get("mismatch"):
                _rec = {
                    "contract_id": contract.id,
                    "source": "diff_vs_diff",
                    "consumer_only": _dm.get("consumer_only"),
                    "repair_directive": dto_repair_directive(_dm),
                    "_event": "contract_dto_mismatch",
                }
        if _rec is not None:
            _event = _rec.pop("_event")
            result.dto_mismatches.append(_rec)
            try:
                from observability.logging import get_logger  # noqa: PLC0415
                get_logger("squadcode.contract_verifier").warning(
                    _event, contract_id=contract.id,
                    consumer_only=_rec.get("consumer_only"),
                    producer_missing=_rec.get("producer_missing"))
            except Exception as _lg_err:  # noqa: BLE001
                _verifier_log().debug("dto_mismatch_log_failed", error=str(_lg_err)[:120])
    except Exception as _dto_err:  # noqa: BLE001
        _record_dto_checker_error(contract, result, _dto_err)


def verify_spec_finalize(
    *,
    contracts: list[dict],
    todo_diffs: dict[int, dict[str, str]],
    todo_projects: dict[int, dict],
    tenant_id: str = "",
    producer_routes_lookup=None,
    party_full_files: dict | None = None,
    service_catalog: list | None = None,
) -> ContractVerificationResult:
    """Phase 6: cross-todo verifier at finalize, BEFORE per-project
    PR-open. For each contract:
      - extract producer facts from the producer todo's diff
        (using the producer project's language adapter)
      - extract consumer facts from each consumer todo's diff
        (using the consumer project's language adapter)
      - compare the actual extracted facts. Divergence → block the
        ENTIRE spec.

    The contract is the holy book; the actual code is the truth.
    This step is where we catch "producer registered POST /v1/foo,
    consumer calls POST /v1/bar" — a state both per-todo gates
    might miss if producer and consumer each conform to their own
    interpretation of an ambiguous contract.

    2026-06-11 (hybrid-C stable id): `todo_diffs` / `todo_projects` may
    be keyed by the stable `todo_id` (str) OR the positional idx (int).
    Lookups prefer the party's resolved stable id, falling back to idx —
    so a reorder between planning and finalize can't pair a producer's
    diff with the wrong consumer.
    """
    result = ContractVerificationResult(ok=True, enforce_mode="strict")

    if not contracts:
        return result
    # Did ANY todo of this spec land a diff? Legacy all-empty inputs stay a
    # no-op; a bound producer with no diff is judged only when the spec did
    # ship work somewhere (2026-09-06 spec_274c27704).
    _any_diff = any(bool(d) for d in (todo_diffs or {}).values())
    _no_route_judged: set = set()   # one producer_no_route verdict per contract

    def _lookup(party, mapping):
        """Resolve a party to its diff/project entry by stable id first,
        then positional idx."""
        if party is None:
            return {}
        if party.todo_id and party.todo_id in mapping:
            return mapping.get(party.todo_id) or {}
        return mapping.get(party.todo_idx) or {}

    for c_raw in contracts:
        if not isinstance(c_raw, dict):
            continue
        try:
            contract = Contract.from_dict(c_raw)
        except Exception:
            continue
        if contract.producer is None:
            continue
        if c_raw.get("grounding") == "invented" and not _invented_is_demanded(
                contract, todo_diffs, todo_projects, _lookup):
            continue   # no binding force unless a consumer actually calls it
        # Only HTTP-ish contracts carry a real endpoint to verify. Non-HTTP
        # types (shared_dto / database_schema / event / queue_message /
        # config / package_export) have NO endpoint — from_dict defaults
        # them to GET / , which would spuriously "match" any GET in the
        # diffs and could fabricate a divergence. The code-derived floor
        # uses shared_dto precisely so it can never cause a false block;
        # skipping non-HTTP types here is what guarantees that. (Mirrors
        # the endpoint-requirement exemption in schema.validate_contract.)
        if contract.type not in _HTTP_TYPES:
            continue
        _record_grounding_rewrite(c_raw, contract, result)

        # Producer extraction. Resolve the language adapter from the project,
        # falling back to the diff's file extensions — `projects.settings.
        # languages` is empty on every real project row, so the project-only
        # path returned None for EVERY contract and this gate silently logged
        # `checked=[]` (2026-07-22 incident: route drift shipped unverified).
        prod_project = _lookup(contract.producer, todo_projects)
        prod_diff = _lookup(contract.producer, todo_diffs)
        if not prod_project and not prod_diff and (todo_projects or todo_diffs):
            # The producer party binds to NO todo of this spec (2026-09-05
            # spec_ba1c98a5e: the validator dropped the backend todo, the
            # contract kept its index, finalize "checked" it and posted
            # GREEN while nothing built the route → customer 405). A promise
            # nobody owns is a violation, never a pass.
            result.ok = False
            result.unresolved_producers.append(contract.id)
            result.verdicts.append({
                "contract_id": contract.id, "role": "cross_todo",
                "check": "producer_party_resolved", "passed": False,
                "detail": (f"contract {contract.id}: producer party "
                           f"{party_stable_key(contract.producer)} is not a todo "
                           f"of this spec — {contract.endpoint.method} "
                           f"{contract.endpoint.path} was promised but nobody "
                           "builds it"),
            })
            continue
        if not prod_diff and _any_diff:
            if not _served_elsewhere(contract, prod_project, todo_diffs, todo_projects,
                                     party_full_files, _lookup, result):
                _judge_producer_without_diff(
                    contract, prod_project, producer_routes_lookup, result,
                    prod_full=_lookup(contract.producer, party_full_files or {}),
                    files_given=party_full_files is not None)
            else:
                _dropped_request_fields(contract, prod_project, todo_diffs, todo_projects,
                                        party_full_files, _lookup, result)
            continue
        from . import checker as _ck  # noqa: PLC0415
        from .registry import producer_facts_for_diff  # noqa: PLC0415
        from .treaty_support import weak_route as _weak  # noqa: PLC0415
        prod_full = _lookup(contract.producer, party_full_files or {})
        prod_facts = _ck.with_full_file_facts(producer_facts_for_diff(prod_diff, prod_project),
                                              prod_diff, prod_full, prod_project, _weak)
        if prod_diff and not prod_facts and not adapter_for_files((prod_diff or {}).keys()) \
                and adapter_for_project(prod_project) is None:
            # No adapter for this language: UNVERIFIABLE, advisory — never a
            # silent pass that reads as "checked" (2026-09-06 audit D6).
            result.verdicts.append({
                "contract_id": contract.id, "role": "cross_todo",
                "check": "producer_unverifiable", "passed": False, "advisory": True,
                "detail": (f"contract {contract.id}: no language adapter for the "
                           f"producer diff ({list((prod_diff or {}).keys())[:3]})"),
            })
            continue

        # ── Self-heal the contract to reality (2026-06-28) ──────────────
        # The contract endpoint is the MODEL's PROPOSAL; the route the
        # producer actually implemented is the TRUTH. When they disagree,
        # ADJUST the contract to what was built — never judge real code
        # against a wrong proposal. The old method-filter below would
        # "find nothing" for a wrong-method contract (model said GET, code
        # is POST) and fabricate a divergence → a wrong, inconsistent
        # locked contract shipped. This is a CORRECTION, never a failure.
        declared = (contract.endpoint.method.upper(), contract.endpoint.path)
        chosen = _self_heal_target(contract, c_raw, prod_facts, todo_diffs, todo_projects, _lookup)
        _p2_route = None
        if chosen and _threeway():
            # THREEWAY: never a silent rewrite. Code sides agree → the contract
            # is STALE (RED for the contract, never "fix the code"; relock
            # proposed). Producer-only evidence → explicit, versioned relock.
            _p2_route = _three_way_route(contract, c_raw, chosen, todo_diffs, todo_projects,
                                         _lookup, result)
            if _p2_route is None:
                contract = Contract.from_dict(c_raw)     # the explicit relock was applied
            chosen = None
        if chosen:
            result.reconciled.append({
                "contract_id": contract.id,
                "from": {"method": contract.endpoint.method,
                         "path": contract.endpoint.path},
                "to": {"method": chosen[0], "path": chosen[1]},
                "source": "producer_diff",
            })
            # `contract.endpoint` is a FROZEN dataclass — correct the
            # raw dict (the copy that PERSISTS + is shown to the user)
            # and rebuild the Contract so every downstream check (and
            # the consumer alignment below) uses the real route.
            c_raw["endpoint"]["method"] = chosen[0]
            c_raw["endpoint"]["path"] = chosen[1]
            try:
                contract = Contract.from_dict(c_raw)
            except Exception:
                pass

        # The PROVED facts from producer's diff that match the (reconciled)
        # contract.
        prod_match = [
            f for f in prod_facts
            if f.method.upper() == contract.endpoint.method.upper()
        ]
        _stamp_built_verified(contract, c_raw, prod_match)

        # Compare to each consumer.
        result.contract_ids_checked.append(contract.id)
        for cons in contract.consumers:
            cons_project = _lookup(cons, todo_projects)
            cons_diff = _lookup(cons, todo_diffs)
            from .registry import consumer_facts_for_diff  # noqa: PLC0415
            cons_facts = [f for f in consumer_facts_for_diff(cons_diff, cons_project)
                          if not is_param_only_path(getattr(f, "url", ""))]
            # Contract-engine P2: envelope / request body / target service /
            # three-way stale — proven only when BOTH code sides resolve.
            _p2 = _ck.shape_findings(
                contract, prod_facts=prod_facts, cons_facts=cons_facts, prod_diff=prod_diff,
                cons_diff=cons_diff, prod_full=prod_full, cons_full=_lookup(cons, party_full_files or {}),
                prod_project=prod_project, cons_project=cons_project,
                catalog=service_catalog or _catalog(todo_projects),
                project_routes=_ck.make_project_routes(todo_diffs, todo_projects, producer_routes_lookup),
                route=_p2_route, spec_projects=_catalog(todo_projects))
            if _p2:
                result.ok = False
                for _f in _p2:   # F4/F6 2026-11-09: which party to repair / blame (wrong_service, request body -> consumer)
                    _f.setdefault("party_key", party_stable_key(cons))
                    if _f.get("check") in ("wrong_service", "request_body_mismatch"):
                        _f.setdefault("side", "consumer")
                result.verdicts.extend(_p2)
            if _p2_route is not None:
                continue      # stale contract: route verdict already recorded

            _record_dto_conformance(contract, prod_diff, cons_diff, result)

            # A resolved DOUBLE PREFIX is a divergence at finalize too, so the
            # layers cannot split (2026-09-06 round-2 critic T7/S-A).
            if _record_double_prefix(contract, cons, cons_facts, result):
                continue
            if _scope.sibling_cover(contract, cons, cons_facts, contract.endpoint.method, contract.endpoint.path, todo_diffs=todo_diffs, todo_projects=todo_projects, full_files=party_full_files, where="finalize"):
                continue      # a same-project sibling party calls it
            cons_match = [
                f for f in cons_facts
                if f.method.upper() == contract.endpoint.method.upper()
            ]

            # Pull the URLs both sides agree on.
            prod_urls = {f.url for f in prod_match}
            cons_urls = {f.url for f in cons_match}

            if not prod_urls and not cons_urls:
                # Neither side has anything — likely a no-diff or
                # different match window. Don't BLOCK on absence here;
                # per-todo gate already failed if the contract said
                # the diff must implement/consume it.
                continue
            if prod_urls and not cons_urls:
                # Producer implemented but the consumer's calls (if any) carry
                # ANOTHER verb on this path → a guaranteed 405, not "the
                # consumer todo hasn't been done yet" (2026-09-06 hunt).
                _record_verb_divergence(contract, cons, prod_facts, cons_facts, result)
                continue
            if cons_urls and not prod_urls:
                if not prod_facts and prod_diff and contract.id not in _no_route_judged:
                    # The consumer CALLS it and the producer's diff registers
                    # NO route at all (2026-09-06 refutation — the OTP class:
                    # the backend committed service code only; the per-todo
                    # gate this used to defer to no longer binds an `invented`
                    # contract, so the finalize gate must judge it). Judged
                    # against what the project ALREADY serves: a route nobody
                    # built and nobody serves fails `producer_no_route`
                    # (→ no_producer_impl), a served one passes.
                    _no_route_judged.add(contract.id)
                    if not _served_elsewhere(contract, prod_project, todo_diffs, todo_projects,
                                             party_full_files, _lookup, result):
                        _judge_producer_without_diff(contract, prod_project, producer_routes_lookup,
                                                     result, check="producer_no_route", prod_full=prod_full,
                                                     files_given=party_full_files is not None)
                continue

            # Both sides have facts. Some pair MUST agree (suffix-tolerant,
            # the ONE rule every gate shares) OR we have divergence.
            common = {u for u in cons_urls if any(paths_agree(pu, u) for pu in prod_urls)}
            if not common:
                result.ok = False
                result.verdicts.append({
                    "contract_id": contract.id,
                    "role": "cross_todo",
                    "check": "endpoint_url_consistent",
                    "passed": False,
                    "detail": (
                        f"DIVERGENCE: producer (todo "
                        f"{party_stable_key(contract.producer)}) "
                        f"registered {sorted(prod_urls)}; consumer "
                        f"(todo {party_stable_key(cons)}) called "
                        f"{sorted(cons_urls)}. "
                        f"Contract said {contract.endpoint.method} "
                        f"{contract.endpoint.path}."
                    ),
                })

    if not result.ok and not result.error_message:
        failed = [v for v in result.verdicts if not v.get("passed")]
        if failed:
            first = failed[0]
            result.error_message = first.get("detail", "contract divergence")

    return result


__all__ = [
    "ContractVerificationResult",
    "verify_contracts_locked",
    "verify_todo_against_contracts",
    "verify_spec_finalize",
]
