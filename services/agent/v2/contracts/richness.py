"""v2/contracts/richness.py — contract richness classification (2026-06-24).

## Why this module exists

The `contract_fire_rate` benchmark (api/admin_benchmark.py) answers a
question we have already won: "does a multi-project spec emit *a*
contract?" The hard-check (spec_generator.py `_validate_spec_json`)
forces presence, and the deterministic floor (derive.py) guarantees a
`shared_dto` link even when the model emits nothing. So presence is a
solved, over-counted signal.

The question that actually predicts integration safety is RICHNESS:
*can the contract that exists be verified against real code?* A contract
that passes the hard-check can still be hollow —

  - a derived `shared_dto` floor link (no endpoint, exempt from every
    AST check — derive.py:14-23), or
  - an `http_api` whose request/response shapes are `type: "any"`
    (JsonShape disables shape checking on "any" — schema.py JsonShape
    docstring), or
  - an endpoint with no declared error shapes.

The AST adapters can only prove what the contract declares. A hollow
contract is therefore un-verifiable: fire-rate reads green while
adherence checking has nothing to bite on. This module makes that gap
measurable.

## What it does

Pure, dependency-free classification over the contract WIRE dict (the
plain dict that ships inside a spec's JSON — see schema.py
`Contract.from_dict`). It handles BOTH wire forms the model emits:

  - Section-5 flat form: top-level `endpoint`, `request_body`,
    `response_body`, `error_statuses`.
  - Example B/C nested form: `boundary`, `schema.request_body`,
    `schema.success.body`, `schema.errors`.

It is deliberately read-only and never raises on malformed input — a
benchmark / repair-feedback helper must never be the thing that fails a
customer spec. Unknown shapes degrade to the lowest tier, not an error.

This module computes signal only. It does NOT gate, block, or mutate.
Wiring into the benchmark (P2) and the repair funnel (P3) happens in
their own call sites; both consume the pure functions here.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

# Mirror of schema.py — kept as a literal (not imported) so this module
# stays import-light and usable from the benchmark/worker without pulling
# the full schema module. If schema.py changes these sets, update here;
# the test suite pins the expected membership.
_HTTP_TYPES = frozenset(
    {"http_api", "frontend_service", "webhook", "generated_client"}
)
_ANY_TYPE = "any"
_DEFAULT_TYPE = "http_api"  # schema.py: `type` defaults to http_api when omitted


# ── Richness tiers (ordered, low → high) ──────────────────────────────
# A contract sits at the HIGHEST tier whose requirement it satisfies,
# AND every lower tier it depends on. The ladder is cumulative for HTTP
# contracts: TYPED implies ENDPOINT implies PRESENT.
TIER_DERIVED = 0   # floor-only shared_dto link; exempt from all AST checks
TIER_PRESENT = 1   # a real (model-authored, non-derived) contract exists
TIER_ENDPOINT = 2  # HTTP contract carries a concrete method + path
TIER_TYPED = 3     # carries a non-"any" request OR response shape
TIER_ERRORS = 4    # declares at least one error status/shape
TIER_NAMED = 5     # carries agreed names (anti-divergence for parallel todos)

_TIER_LABELS = {
    TIER_DERIVED: "derived",
    TIER_PRESENT: "present",
    TIER_ENDPOINT: "endpoint",
    TIER_TYPED: "typed",
    TIER_ERRORS: "errors",
    TIER_NAMED: "named",
}

# ── Richness violation codes (advisory — NEVER blocking) ──────────────
# These mirror the spirit of spec_contract.Violation but are intentionally
# decoupled: richness is a WARN/repair signal, never a hard reject, so it
# must not reuse the blocking-severity machinery. The repair funnel (P3)
# maps these into evidence-rich feedback; the benchmark (P2) counts them.
V_HTTP_NO_SCHEMA = "CONTRACT_HTTP_NO_SCHEMA"          # no req and no resp body at all
V_TYPE_ANY_ON_BOUNDARY = "CONTRACT_TYPE_ANY_ON_BOUNDARY"  # body(ies) present but all "any"
V_NO_ERROR_SHAPES = "CONTRACT_NO_ERROR_SHAPES"        # no declared error status/shape


@dataclass(frozen=True)
class RichnessViolation:
    code: str
    contract_id: str
    detail: str


@dataclass(frozen=True)
class RichnessReport:
    contract_id: str
    contract_type: str
    is_derived: bool
    is_http: bool
    tier: int
    tier_label: str
    violations: tuple[RichnessViolation, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class RichnessSummary:
    """Spec-level rollup for the benchmark (P2)."""
    total: int
    derived: int          # floor-only shared_dto links
    real: int             # non-derived contracts (the denominator that matters)
    http: int             # real contracts that are an HTTP type
    typed: int            # real HTTP contracts at TIER_TYPED or above
    with_errors: int      # real HTTP contracts declaring error shapes
    tier_histogram: dict[str, int] = field(default_factory=dict)
    violations: tuple[RichnessViolation, ...] = field(default_factory=tuple)


# ──────────────────────────────────────────────────────────────────────
# Field extraction — tolerant of both wire forms.
# ──────────────────────────────────────────────────────────────────────
def _as_dict(v: Any) -> dict:
    return v if isinstance(v, dict) else {}


def contract_type(contract: dict) -> str:
    t = str(_as_dict(contract).get("type") or "").strip().lower()
    return t or _DEFAULT_TYPE


def is_derived(contract: dict) -> bool:
    """A floor-derived linkage. derive.py emits `type="shared_dto"` and an
    in-memory `_derived: True` marker that is stripped before persistence
    (derive.py docstring). So we treat the explicit marker OR the
    shared_dto type as derived — the floor is the only source of
    shared_dto today, and either way it is exempt from AST verification.
    """
    c = _as_dict(contract)
    if c.get("_derived") is True:
        return True
    return contract_type(c) == "shared_dto"


def is_http_type(contract: dict) -> bool:
    return contract_type(contract) in _HTTP_TYPES


def endpoint_of(contract: dict) -> Optional[tuple[str, str]]:
    """(METHOD, path) from either `endpoint` (flat form) or `boundary`
    (nested form). Returns None when neither carries a usable method+path.
    """
    c = _as_dict(contract)
    # Try each form; return the FIRST that carries a real method+path. A
    # partial `endpoint` (path-only) must fall through to a complete `boundary`
    # rather than yield None (else a legit boundary contract reads as weak).
    for key in ("endpoint", "boundary"):
        src = _as_dict(c.get(key))
        method = str(src.get("method") or "").strip().upper()
        path = str(src.get("path") or "").strip()
        if method and path:
            return (method, path)
    return None


def _request_shape(contract: dict) -> Optional[dict]:
    c = _as_dict(contract)
    schema = _as_dict(c.get("schema"))
    return _as_dict(c.get("request_body")) or _as_dict(schema.get("request_body")) or None


def _response_shape(contract: dict) -> Optional[dict]:
    c = _as_dict(contract)
    schema = _as_dict(c.get("schema"))
    if c.get("response_body"):
        return _as_dict(c.get("response_body"))
    # nested form: schema.success.body
    success = _as_dict(schema.get("success"))
    body = _as_dict(success.get("body"))
    return body or None


def _shape_is_typed(shape: Optional[dict]) -> bool:
    """A shape is 'typed' when it declares a concrete (non-any) type. An
    empty shape or `type: "any"` disables AST shape checking, so it counts
    as untyped — the whole point of the richness signal.
    """
    if not shape:
        return False
    t = str(shape.get("type") or _ANY_TYPE).strip().lower()
    return t != _ANY_TYPE and t != ""


def _declared_errors(contract: dict) -> list:
    """Error shapes from either `error_statuses` (flat: list[int]) or
    `schema.errors` (nested: list[{status, code, ...}])."""
    c = _as_dict(contract)
    flat = c.get("error_statuses")
    if isinstance(flat, (list, tuple)) and flat:
        return list(flat)
    schema = _as_dict(c.get("schema"))
    nested = schema.get("errors")
    if isinstance(nested, (list, tuple)) and nested:
        return list(nested)
    return []


def _has_names(contract: dict) -> bool:
    names = _as_dict(_as_dict(contract).get("names"))
    return any(str(v).strip() for v in names.values())


# ──────────────────────────────────────────────────────────────────────
# Classification
# ──────────────────────────────────────────────────────────────────────
def classify(contract: dict) -> RichnessReport:
    """Classify one contract dict into a richness tier + advisory
    violations. Pure; never raises."""
    c = _as_dict(contract)
    cid = str(c.get("id") or "").strip() or "<no-id>"
    ctype = contract_type(c)
    derived = is_derived(c)
    http = is_http_type(c)

    if derived:
        return RichnessReport(
            contract_id=cid, contract_type=ctype, is_derived=True,
            is_http=False, tier=TIER_DERIVED,
            tier_label=_TIER_LABELS[TIER_DERIVED],
        )

    req = _request_shape(c)
    resp = _response_shape(c)
    has_typed_shape = _shape_is_typed(req) or _shape_is_typed(resp)
    has_any_shape = bool(req) or bool(resp)
    has_errors = bool(_declared_errors(c))

    # Tier: start at PRESENT (a real contract exists) and climb. The
    # ladder is strictly cumulative for HTTP contracts — the endpoint is
    # the load-bearing thing the AST verifier matches on, so a typed body
    # without an endpoint cannot climb past PRESENT (it can't be checked).
    tier = TIER_PRESENT
    if http:
        if endpoint_of(c) is not None:
            tier = TIER_ENDPOINT
            if has_typed_shape:
                tier = TIER_TYPED
                if has_errors:
                    tier = TIER_ERRORS
                    if _has_names(c):
                        tier = TIER_NAMED
    else:
        # Non-HTTP real contracts (shared_dto excluded above; this is
        # event/database_schema/etc.) are not endpoint-verifiable today.
        # They count as PRESENT and, if named, NAMED — but never claim a
        # tier that implies AST verifiability they don't have.
        if _has_names(c):
            tier = TIER_NAMED

    # ── Advisory violations: ONLY for real HTTP contracts. ────────────
    # Non-HTTP types carry no endpoint the adapters verify, so demanding
    # a schema on them would be noise.
    violations: list[RichnessViolation] = []
    if http:
        if not has_any_shape:
            violations.append(RichnessViolation(
                V_HTTP_NO_SCHEMA, cid,
                "HTTP contract declares neither a request nor a response "
                "body; the AST verifier can only check method+path.",
            ))
        elif not has_typed_shape:
            violations.append(RichnessViolation(
                V_TYPE_ANY_ON_BOUNDARY, cid,
                "HTTP contract's request/response shapes are all `type: "
                "\"any\"`; shape conformance cannot be verified.",
            ))
        if not has_errors:
            violations.append(RichnessViolation(
                V_NO_ERROR_SHAPES, cid,
                "HTTP contract declares no error statuses; failure-path "
                "conformance is unspecified.",
            ))

    return RichnessReport(
        contract_id=cid, contract_type=ctype, is_derived=False,
        is_http=http, tier=tier, tier_label=_TIER_LABELS[tier],
        violations=tuple(violations),
    )


def summarize(contracts: Any) -> RichnessSummary:
    """Roll up a spec's contract list for the benchmark (P2-T2).

    Crucially, the `real` count EXCLUDES derived `shared_dto` floor links
    — counting them (as `contract_fire_rate` does today) inflates the
    presence number while contributing zero adherence-checkable
    boundaries. The richness metric must be honest about its denominator.
    """
    if not isinstance(contracts, (list, tuple)):
        contracts = []
    reports = [classify(c) for c in contracts if isinstance(c, dict)]

    histogram: dict[str, int] = {label: 0 for label in _TIER_LABELS.values()}
    all_viol: list[RichnessViolation] = []
    derived = real = http = typed = with_errors = 0
    for r in reports:
        histogram[r.tier_label] = histogram.get(r.tier_label, 0) + 1
        if r.is_derived:
            derived += 1
            continue
        real += 1
        if r.is_http:
            http += 1
            if r.tier >= TIER_TYPED:
                typed += 1
            if r.tier >= TIER_ERRORS:
                with_errors += 1
        all_viol.extend(r.violations)

    return RichnessSummary(
        total=len(reports), derived=derived, real=real, http=http,
        typed=typed, with_errors=with_errors,
        tier_histogram=histogram, violations=tuple(all_viol),
    )


# ──────────────────────────────────────────────────────────────────────
# Execution policy (2026-07-05, QUALITY v3 Tier 1b)
# ──────────────────────────────────────────────────────────────────────
# Richness violations stay ADVISORY (never a hard reject — that would fail the
# customer on an internal verdict, violating I1). But ONE condition is a real
# drift hazard: a cross-todo HTTP contract that a consumer depends on whose
# RESPONSE shape is untyped. With no typed response, producer and consumer are
# free to invent different field names — exactly prod spec_77d21d (backend
# returned skippedCourses, frontend read skippedCourseIds). The repair funnel
# uses this to redo spec-gen EARLY and pin the response (block → internal redo,
# cheap), never to reject. Thin ERROR/REQUEST shapes do NOT endanger the
# response DTO, so they are deliberately excluded — over-triggering a re-do
# wastes model cost for no correctness gain.
_REAL_VERBS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})


def weak_method_http_contracts(contracts: Any) -> list[str]:
    """IDs of real HTTP contracts whose endpoint method is missing / `ANY` / not a
    concrete HTTP verb. Such a method pins nothing — route enforcement can't
    converge two sides on a verb that matches everything. Pure; never raises."""
    out: list[str] = []
    try:
        for c in (contracts or []):
            cd = _as_dict(c)
            if not cd or is_derived(cd) or not is_http_type(cd):
                continue
            ep = endpoint_of(cd)
            method = (ep[0] if ep else "").strip().upper()
            if method not in _REAL_VERBS:
                cid = str(cd.get("id") or "").strip()
                if cid and cid not in out:
                    out.append(cid)
    except Exception:
        return out
    return out


def response_untyped_consumer_contracts(contracts: Any) -> list[str]:
    """IDs of real HTTP contracts that have >=1 consumer but whose response
    shape is untyped (absent or `type:any`) — the precise set that lets
    producer/consumer response field names drift. Pure; never raises."""
    out: list[str] = []
    try:
        for c in (contracts or []):
            cd = _as_dict(c)
            if not cd or is_derived(cd) or not is_http_type(cd):
                continue
            consumers = cd.get("consumers")
            if not (isinstance(consumers, (list, tuple)) and consumers):
                continue
            if not _shape_is_typed(_response_shape(cd)):
                cid = str(cd.get("id") or "").strip()
                if cid and cid not in out:
                    out.append(cid)
    except Exception:
        return out
    return out


def _party_project_id(party: Any) -> str:
    return str(_as_dict(party).get("project_id") or "").strip()


def is_cross_project_http(contract: Any) -> bool:
    """True when a real HTTP contract has a producer and >=1 consumer in a
    DIFFERENT project — the blast radius the enforce-repair guarantee bounds
    itself to (two repos, two independent LLM executions, spec_9b1888). Pure
    dict access only (via `_as_dict`), so it can't raise — no swallow needed."""
    cd = _as_dict(contract)
    if not cd or is_derived(cd) or not is_http_type(cd):
        return False
    prod_pid = _party_project_id(cd.get("producer"))
    if not prod_pid:
        return False
    consumers = cd.get("consumers")
    if not isinstance(consumers, (list, tuple)):
        return False
    for cons in consumers:
        cons_pid = _party_project_id(cons)
        if cons_pid and cons_pid != prod_pid:
            return True
    return False


def cross_project_untyped_http_contracts(contracts: Any) -> list[str]:
    """IDs of CROSS-PROJECT HTTP contracts (producer project != a consumer's
    project) whose response shape is still untyped. This is the mandatory-pin
    set (STEP A): unlike `response_untyped_consumer_contracts` (any cross-todo
    consumer, same repo included), a cross-project endpoint means two repos and
    two independent executions with nothing but the treaty to hold them
    together — so its response MUST be frozen or the finalize enforce-repair has
    no treaty to conform to. Pure dict access only; can't raise."""
    out: list[str] = []
    if not isinstance(contracts, (list, tuple)):
        return out
    for c in contracts:
        cd = _as_dict(c)
        if not is_cross_project_http(cd):
            continue
        if not _shape_is_typed(_response_shape(cd)):
            cid = str(cd.get("id") or "").strip()
            if cid and cid not in out:
                out.append(cid)
    return out
