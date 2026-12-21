"""Treaty-verify row builders + tri-state helpers (split out of contract_registry).

`contract_registry.py` is a frozen god-module (ratchet), so the pure row/text
helpers of the STEP-C treaty verify live here and are re-exported there under
their old private names. New in the 2026-10-21 tri-state rebuild:

  * `log_error` — an exception while judging one side is UNKNOWN
    (reason `checker_error`, WARNING log), never a silent "no drift".
  * `consumer_mismatch_row` — a consumer whose calls don't match the treaty is
    judged on PROOF only: a stale contract (both code sides agree with each
    other) / a related wrong call → proven drift; an unresolvable call or no
    call for this endpoint at all → UNKNOWN.
  * `weak_route` — producer facts that name no full route (unresolved
    constant, leading param = prefix lost outside the hunk) are not evidence of
    "never built".
"""
from __future__ import annotations

import re

from observability.logging import get_logger
from v2.contracts.resolve import is_param_only_path, is_related_drift, paths_agree
from v2.contracts.resolve import routes_agree as _routes_agree
from v2.contracts.schema import party_stable_key
from v2.contracts.verdict import DRIFT_REASONS

_log = get_logger("squadcode.contracts.treaty")

# A route the extractor could NOT fully resolve from the diff alone (risk #3):
# it interpolates a constant / base-path that lives in ANOTHER file
#   `${BASE_PATH}/${Routes.AuthOtp}`  ·  `{{api}}/x`  ·  AUTH_ENDPOINTS.LOGIN
# The concrete path is unknowable without the repo's other files, so it must
# NOT be judged MATCH or DRIFT — it is UNVERIFIABLE (fail-closed, risk #2),
# never a false "wrong endpoint" that triggers a wrong repair.
UNRESOLVED_ROUTE_RE = re.compile(
    r"\$\{|\{\{|`|<%|"                       # template interpolations
    r"\b[A-Z][A-Za-z0-9_]*\.[A-Za-z_]"       # CONST.member reference
)


def is_unresolved_route(url: str) -> bool:
    """True when the emitted path still carries an unresolved constant/base-path
    reference — its concrete value lives in a file outside this diff."""
    return bool(url) and bool(UNRESOLVED_ROUTE_RE.search(url))


def weak_route(url: str) -> bool:
    """Tri-state only: a producer fact that cannot prove a route is ABSENT —
    unresolved constant, param-only, or a LEADING param segment (a C#
    `[HttpGet("{id}/x")]` whose class `[Route]` sat outside the hunk). Always
    False with the flag off (legacy behaviour)."""
    u = str(url or "")
    first = next((s for s in u.strip("/").split("/") if s), "")
    return is_unresolved_route(u) or is_param_only_path(u) or first.startswith(("{", "<", ":"))


def endpoint_conform_directive(side: str, t_method: str, t_path: str,
                               got_method: str, got_path: str) -> str:
    """Corrective instruction re-grounding a drifted method/path onto the
    frozen treaty endpoint. When no endpoint was emitted at all (the no-facts
    case — e.g. the producer shipped a service-layer/migration change but never
    registered the route, spec_4092b8c4 2026-08-18), the directive says so
    explicitly instead of rendering a confusing empty-backticks diff."""
    if not (got_method or got_path):
        _do = ("register/implement" if side == "producer" else "call")
        return (
            "## CRITICAL — cross-project endpoint MISSING from this change\n"
            f"This {side} todo changed code but no "
            + ("route registration for" if side == "producer" else "HTTP call to")
            + f" the locked contract endpoint `{t_method} {t_path}` could be "
            f"found in the diff. The other repo depends on exactly "
            f"`{t_method} {t_path}` existing. You MUST {_do} EXACTLY "
            f"`{t_method} {t_path}` (same method, same path including any path "
            "params) in this repo — extending an internal/service method or a "
            "different existing route is NOT sufficient; the contract endpoint "
            "itself must exist in the code. Do NOT invent a second route for "
            "the same operation."
        )
    return (
        "## CRITICAL — cross-project endpoint diverges from the locked contract\n"
        f"The {side} emitted `{got_method} {got_path}` but the locked contract's "
        f"endpoint is `{t_method} {t_path}`. This is the source of truth — the "
        f"other repo implements/calls exactly `{t_method} {t_path}`. Change the "
        f"{side} to use EXACTLY `{t_method} {t_path}` (same method, same path "
        "including any path params) so both repos meet on ONE endpoint. Do NOT "
        "invent a second route for the same operation."
    )


def param_only_row(contract_id, side: str, party, t_method: str, t_path: str) -> dict:
    """The unverifiable drift row for an all-param-only fact set: NOT
    `no_facts` (re-executing cannot make a prefix-lost `{id}` extractable),
    so the repair loop P1.5-skips it and it stays residual (fail-closed)."""
    return {
        "contract_id": contract_id, "side": side, "party_key": party_stable_key(party),
        "reason": "unverifiable", "unverifiable": True, "no_facts": False,
        "param_only": True,
        "treaty_endpoint": (t_method, t_path), "emitted_endpoint": ("", ""),
        "directive": endpoint_conform_directive(side, t_method, t_path, "", ""),
    }


def drift_endpoint_label(d: dict) -> str:
    """Render a drift row's endpoint as "POST /path", never the raw tuple.
    str(('POST','/api/courses/course')) leaked the Python tuple repr straight
    into a customer bubble (2026-10-14, Example). Pure."""
    ep = (d or {}).get("treaty_endpoint")
    if isinstance(ep, (list, tuple)):
        return " ".join(str(x) for x in ep if x).strip()
    return str(ep or "").strip()


def drift_honest_note(drift: list) -> str:
    """The customer-facing honest note for residual cross-service drift after
    the repair budget is exhausted (NON-BLOCKING, I1). Renders the endpoint
    cleanly and warns against merging one side on its own (2026-10-14,
    spec_984af46a0). Tri-state: when NO row is a proven mismatch the note is
    neutral — "couldn't verify", not "don't merge"."""
    rows = [d for d in (drift or []) if isinstance(d, dict)]
    eps = sorted({drift_endpoint_label(d) for d in rows if drift_endpoint_label(d)})
    eps_str = ", ".join(eps[:3]) + (" and others" if len(eps) > 3 else "")
    if not any(str(d.get("reason") or "") in DRIFT_REASONS for d in rows):
        return ("ℹ️ I couldn't automatically verify the shared API for " + eps_str
                + " (not a proven problem) — worth a quick look that both sides line up.")
    return (
        "Heads up: I couldn't fully verify that every service agrees on the "
        "shared API for " + eps_str + ". Please check both sides line up before "
        "merging — and don't merge one side on its own if the other part of this "
        "change didn't land, or it can send or expect data the other side can't "
        "handle."
    )


def log_error(out: dict, contract_id: str, side: str, party, t_method: str,
              t_path: str, err: Exception) -> None:
    """An exception while judging ONE side of the treaty. Legacy: debug log and
    nothing recorded (the side read as "no drift" — fail-OPEN, audit §3).
    Tri-state: WARNING + an UNKNOWN `checker_error` row (neutral, never RED,
    never repaired)."""
    _log.warning("contract_treaty_checker_error", contract_id=str(contract_id)[:60],
                 side=side, error=f"{type(err).__name__}: {err}"[:200])
    out["checked"] = int(out.get("checked") or 0) + 1
    out.setdefault("drift", []).append({
        "contract_id": contract_id, "side": side, "party_key": party_stable_key(party),
        "reason": "checker_error", "unverifiable": True, "no_facts": False,
        "checker_error": True, "error": f"{type(err).__name__}: {err}"[:200],
        "treaty_endpoint": (t_method, t_path), "emitted_endpoint": ("", ""),
        "directive": "",
    })


def _py_unresolved(cons_diff: dict) -> int:
    try:
        from v2.contracts.python import unresolved_consumer_calls  # noqa: PLC0415
        py = {k: v for k, v in (cons_diff or {}).items() if str(k).endswith((".py", ".pyi"))}
        return unresolved_consumer_calls(py) if py else 0
    except Exception as e:  # noqa: BLE001
        _log.warning("contract_treaty_unresolved_probe_failed", error=str(e)[:160])
        return 1          # can't tell → treat as unresolvable (UNKNOWN), never RED


def required_missing(tv: dict, contract) -> list:
    """Producer fields the contract REQUIRES and the producer omits. With
    contract-envelope on, an optional (declared, not required) response
    property the producer leaves out is not a break (prod cd7593d3: contract
    listed courseId as optional, producer returned {nextId, lectureId}, every
    consumer reads nextId). Legacy: every declared field."""
    missing = list((tv or {}).get("producer_missing") or [])
    if not missing:
        return missing
    try:
        sh = contract.response_body.to_dict() if contract.response_body is not None else {}
    except Exception as e:  # noqa: BLE001
        _log.warning("contract_required_fields_read_failed", error=str(e)[:120])
        return missing
    if str((sh or {}).get("type") or "").lower() == "array":
        sh = (sh or {}).get("items") or {}
    req = {str(r).lower() for r in ((sh or {}).get("required") or [])}
    return [f for f in missing if str(f).lower() in req] if req else []


def _sibling_endpoints(siblings, t_method: str, t_path: str) -> set:
    out = set()
    for c in siblings or []:
        ep = (c or {}).get("endpoint") if isinstance(c, dict) else None
        if isinstance(ep, dict) and ep.get("path"):
            k = (str(ep.get("method") or "").upper(), str(ep["path"]))
            if k != (t_method.upper(), t_path):
                out.add(k)
    return out


def _names_treaty_path(cons_diff: dict, t_path: str) -> bool:
    """An ADDED line quotes the treaty path's static prefix (and its static
    tail, if any): the consumer names this endpoint through a constant whose
    call we could not resolve -> can't-see, not proof of a wrong call."""
    segs = [s for s in str(t_path or "").split("/") if s]
    i = next((n for n, s in enumerate(segs) if s.startswith(("{", "<", ":"))), len(segs))
    head = "/" + "/".join(segs[:i])
    tail = "/".join(s for s in segs[i + 1:] if not s.startswith(("{", "<", ":")))
    if len(head) < 5:
        return False
    pat = re.compile(r"""['"\x60]""" + re.escape(head) + r"""(?:['"\x60/?$]|\Z)""")
    for d in (cons_diff or {}).values():
        for ln in str(d or "").splitlines():
            if ln.startswith("+") and pat.search(ln) and (not tail or tail in ln):
                return True
    return False


def consumer_mismatch_row(out: dict, contract_id: str, cons, cfacts: list, cons_diff: dict,
                          t_method: str, t_path: str, c_method: str, c_path: str,
                          prod_concrete: set, producer_diverged: bool, siblings=None) -> dict:
    """The drift row for a consumer none of whose calls agree with the treaty."""
    base = {"contract_id": contract_id, "side": "consumer",
            "party_key": party_stable_key(cons), "treaty_endpoint": (t_method, t_path)}
    # 1. Both code sides agree with EACH OTHER but not with the contract → the
    #    contract is the stale party (proven drift, never "fix the code").
    if producer_diverged:
        agree = next((f for f in cfacts if any(
            _routes_agree((f.method or "").upper(), f.url or "", pm, pp)
            or _routes_agree(pm, pp, (f.method or "").upper(), f.url or "")
            for (pm, pp) in prod_concrete)), None)
        if agree is not None:
            for d in out.get("drift") or []:
                if d.get("contract_id") == contract_id and d.get("side") == "producer" \
                        and d.get("reason") == "wrong_endpoint":
                    d["reason"], d["directive"] = "stale_contract", ""
            em = ((agree.method or "").upper(), agree.url or "")
            return {**base, "reason": "stale_contract", "unverifiable": False,
                    "emitted_endpoint": em, "directive": "",
                    "detail": "producer and consumer agree on "
                              f"{em[0]} {em[1]}; the contract says {t_method} {t_path}"}
    # 1b. evidence must be about THIS contract: calls
    #     that serve a SIBLING contract of the spec prove nothing about this one
    #     (prod 048dedca / c2a6d1a7: "wrong endpoint" = the list call of another
    #     contract), and a quoted constant naming the treaty path means the
    #     real call exists but did not resolve (074ba33c) -> UNKNOWN.
    sib = _sibling_endpoints(siblings, t_method, t_path)
    own = [f for f in cfacts if not any(_routes_agree((f.method or "").upper(), f.url or "", m, p)
                                         for m, p in sib)]
    same_path = any(paths_agree(f.url or "", t_path) for f in own)   # wrong VERB stays provable
    if not own or (not same_path and _names_treaty_path(cons_diff, t_path)):
        return {**base, "reason": "unverifiable", "unverifiable": True, "no_facts": False,
                "emitted_endpoint": (c_method, c_path), "directive": "",
                "detail": "consumer calls belong to other contracts / endpoint named via an unresolved constant"}
    cfacts = own
    # 2. A call we could not resolve may BE the treaty call → UNKNOWN.
    if any(is_unresolved_route(getattr(f, "url", "") or "") for f in cfacts) \
            or _py_unresolved(cons_diff):
        return {**base, "reason": "unverifiable", "unverifiable": True, "no_facts": False,
                "emitted_endpoint": (c_method, c_path), "directive": ""}
    # 3. A resolved call ABOUT this endpoint that differs → proven drift.
    rel = next((f for f in cfacts if is_related_drift((t_method, t_path),
                                                      (f.method or "").upper(), f.url or "")), None)
    if rel is not None:
        em = ((rel.method or "").upper(), rel.url or "")
        return {**base, "reason": "wrong_endpoint", "unverifiable": False,
                "emitted_endpoint": em,
                "directive": endpoint_conform_directive("consumer", t_method, t_path, *em)}
    # 4. Every call in the diff resolved, none is the treaty endpoint: the
    #    consumer provably calls something else (spec_9b1888: POST
    #    /bundleofferreport vs GET /bundle-offer-purchases) → proven drift.
    return {**base, "reason": "wrong_endpoint", "unverifiable": False,
            "emitted_endpoint": (c_method, c_path),
            "directive": endpoint_conform_directive("consumer", t_method, t_path,
                                                    c_method, c_path)}


__all__ = ["UNRESOLVED_ROUTE_RE", "consumer_mismatch_row", "drift_endpoint_label",
           "drift_honest_note", "endpoint_conform_directive", "is_unresolved_route",
           "log_error", "param_only_row", "weak_route"]
