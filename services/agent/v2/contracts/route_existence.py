"""v2/contracts/route_existence.py — the resource-overlap predicate for the
consumer→producer route-existence gate.

The spec_4b05946dab664d4f proof (2026-08-04). The frontend (New Panel) built a
ticket UI that calls an INVENTED route contract — `GET /v1/tickets`,
`POST /v1/tickets/{id}/messages`, `PATCH /v1/tickets/{id}/status`. The backend
(v1API) concluded NO_CHANGES ("the ticket system is already fully built"). It IS
built — but at DIFFERENT routes under `[Route("api/settings")]`:
`GET api/settings/tickets`, `POST api/settings/updateticket`, … and there is NO
messages endpoint at all. So EVERY frontend call 404s and the spec shipped
"complete" with a broken feature.

Nothing caught it: the finalize consumer-audit is DIFF-based and a no_diff backend
contributes zero producer facts; route_coherence is the MIRROR direction (backend
removes a route a sibling calls, not "consumer calls a route no producer serves").

This module is the pure, deterministic PREDICATE that decides, for one consumer
HTTP call and the set of routes a producer ACTUALLY serves, whether the call:
  * MATCH    — a producer serves this exact resource-path (after base-prefix fold)
  * MISMATCH — the RESOURCE exists on the producer, but NOT at the called path
               (high-signal 404 risk — the ticket case; the gate FIRES)
  * ABSENT   — the resource appears nowhere on the producer (could be a genuinely
               new endpoint the backend adds, or an external/3rd-party URL — LOW
               signal, stay SILENT to avoid false positives)

Why not exact `_cmp_key`: consumer `/v1/tickets` and producer `api/settings/tickets`
differ by more than a base prefix, so exact match wrongly says "new route" for
every prefix skew. Why not last-segment overlap: `api/settings/tickets` shares
`tickets` with `/v1/tickets`, so pure overlap wrongly says MATCH and misses the
404. The predicate threads the needle: fold KNOWN base prefixes (api/v1/v2…),
require EXACT remainder equality for MATCH, and split the non-match into
MISMATCH (resource present elsewhere → fire) vs ABSENT (silent).

Pure, never raises. The gate that consumes it is flag-gated + shadow-first.
"""
from __future__ import annotations

import re

_TRUTHY = {"1", "true", "yes", "on"}

# Leading path tokens that are API base/version scaffolding, not resource
# identity. Folded off BOTH sides before comparison so `/v1/tickets` and
# `/api/tickets` compare equal on the resource path. NOT resource segments
# (a controller like `settings` is meaningful and is never stripped).
_BASE_TOKENS = frozenset({"api", "v1", "v2", "v3", "rest", "public", "internal"})
# Any API-version segment is base scaffolding too (2026-09-06 refutation): the
# fixed token set missed `v4`, ASP.NET's `v1.0` and the `v{version}` template,
# so a versioned API read as `mismatch` → route_not_served → RED.
_VERSION_SEG = re.compile(r"^v(\d+(\.\d+)*|\{[^}]*\})$", re.IGNORECASE)

_ID_SEG = re.compile(r"^(\{[^}]*\}|\$\{[^}]*\}|:[\w-]+|\d+|[0-9a-f]{8,}|me)$", re.IGNORECASE)


def _is_base_seg(seg: str) -> bool:
    return seg in _BASE_TOKENS or bool(_VERSION_SEG.match(seg))


def _segments(url: str) -> list[str]:
    """Path segments of a URL/route: strip base interpolations, scheme+host,
    query, fragment (the SHARED `resolve._strip_base` — Ruby `#{base}` and the
    collapsed `/https:/host/` form included; the local strip truncated a Ruby
    call at `#` so a real 404 went silent); drop empties; fold id-ish segments
    ({id}, ${id}, :id, 123, a UUID, `me`) to `{}`."""
    from v2.contracts.resolve import _strip_base as _resolve_strip_base  # noqa: PLC0415
    s = _resolve_strip_base(url)
    out: list[str] = []
    for seg in s.split("/"):
        seg = seg.strip()
        if not seg:
            continue
        out.append("{}" if _ID_SEG.match(seg) else seg.lower())
    return out


def _strip_base(segs: list[str]) -> list[str]:
    """Drop leading base/version tokens (api, v1, …). Only the LEADING run — a
    later `api` (rare) is left as a real segment."""
    i = 0
    while i < len(segs) and _is_base_seg(segs[i]):
        i += 1
    return segs[i:]


def _resource_key(url: str) -> str:
    return "/".join(_strip_base(_segments(url)))


def _distinctive(segs: list[str]) -> set:
    """Non-generic, non-id segments that identify the RESOURCE (tickets, orders…)
    — used to decide MISMATCH (resource present) vs ABSENT (nowhere)."""
    return {s for s in segs if s != "{}" and not _is_base_seg(s) and len(s) >= 3}


def _controller_prefix_suffix_match(ckey: str, pkey: str) -> bool:
    """True when the PRODUCER key (`pkey`) is a strictly-shorter trailing suffix of
    the CONSUMER key (`ckey`) carrying a DISTINCTIVE resource segment.

    Why (and why DIRECTIONAL): a C# producer route added in a diff is extracted
    RELATIVE when its controller's class `[Route("api/Reports")]` prefix sits
    OUTSIDE the changed hunk — a new `[HttpDelete("grantedcertificates/{id}")]`
    extracts as `/grantedcertificates/{}` while the consumer calls the full
    `/api/Reports/grantedcertificates/{}`. The producer route is the SHORTER,
    prefix-stripped suffix of the consumer's full path — the SAME endpoint. The
    conformance matcher (route_lock._routes_agree) already folds this; without the
    SAME fold here, route-existence returned `mismatch` → route_not_served → a
    FALSE partial that HELD the PRs on a correctly-built feature (live 2026-09-17,
    spec_83e393ce: DELETE grantedcertificates).

    The direction matters: only the PRODUCER may be the shorter suffix. The
    REVERSE — a shorter CONSUMER call that is a suffix of a longer producer route
    (consumer `/v1/tickets` vs producer `api/settings/tickets`) — is a GENUINE
    mismatch (the resource exists but the consumer calls the wrong/short path), and
    must stay `mismatch`. The distinctive-segment guard stops a bare `{}`/generic
    suffix from folding two different routes. Pure."""
    cs = [s for s in ckey.split("/") if s]
    ps = [s for s in pkey.split("/") if s]
    if not ps or len(ps) >= len(cs):       # producer must be strictly SHORTER (relative)
        return False
    if cs[-len(ps):] != ps:                # producer is a trailing suffix of the consumer
        return False
    return any(s != "{}" and not _is_base_seg(s) and len(s) >= 3 for s in ps)


# A DECLARED route param — the only producer segment allowed to ABSORB a
# consumer literal. Deliberately a SUBSET of `_ID_SEG`: an id-SHAPED literal the
# producer actually serves (`me`, digits, a hex id, `/users/me`) is NOT a param
# and must not absorb (else `/users/export` would match `/users/me`).
_DECLARED_PARAM = re.compile(r"^(\{[^}]*\}|\$\{[^}]*\}|:[\w-]+)$")


def _raw_resource_segs(url: str) -> list[str]:
    """Base-stripped path segments WITHOUT the `_ID_SEG` fold — so a declared
    param (`{id}`/`:id`/`${x}`) stays distinguishable from an id-shaped literal
    the producer genuinely serves. Mirrors `_resource_key`'s base strip."""
    from v2.contracts.resolve import _strip_base as _resolve_strip_base  # noqa: PLC0415
    raw = [seg.strip().lower() for seg in _resolve_strip_base(url).split("/") if seg.strip()]
    i = 0
    while i < len(raw) and _is_base_seg(raw[i]):
        i += 1
    return raw[i:]


_TYPED = re.compile(r"^\{[^}:]+:(int|long|decimal|double|float|guid|bool)\b[^}]*\}$")
_NUMERICISH = re.compile(r"^(\{[^}]*\}|\$\{[^}]*\}|:[\w-]+|-?\d+(\.\d+)?|[0-9a-f]{8}-[0-9a-f-]{27,}|true|false)$")


def _typed_rejects(p: str, c: str) -> bool:
    """A typed route param (`{id:int}`, `{id:guid}`) does not bind a literal of
    another shape — `/v1/leads/by-email` is NOT served by `v1/leads/{id:int}`.
    pr-contract-gate (default on); off = the legacy any-literal bind."""
    if not _TYPED.match(p) or _NUMERICISH.match(c):
        return False
    from v2.contracts import route_auth as _ra  # noqa: PLC0415
    return _ra.enabled()


def _param_unifies(curl: str, ppath: str) -> bool:
    """True when consumer call `curl` resolves to producer route `ppath` by
    binding a DECLARED producer param to the consumer's literal at the same
    depth. Same segment count; every producer segment is a declared param
    (absorbs) OR equals the consumer segment; AND the producer route carries at
    least one DISTINCTIVE literal (non-base, len≥3) so an all-param catch-all
    (`/{id}`, `/:id`) can't absorb an arbitrary call. ASYMMETRIC: only a
    producer PARAM absorbs; a consumer id-value never binds a producer literal.
    Works on RAW (un-folded) segments so an id-shaped literal the producer
    serves (`/users/me`) is a literal, not an absorber."""
    cs = _raw_resource_segs(curl)
    ps = _raw_resource_segs(ppath)
    if not ps or len(ps) != len(cs):
        return False
    has_distinctive_literal = False
    for p, c in zip(ps, cs):
        if _DECLARED_PARAM.match(p):
            if _typed_rejects(p, c):   # {id:int} never binds `by-email` (ASP.NET answers 404)
                return False
            continue
        if p != c:
            return False
        if not _is_base_seg(p) and len(p) >= 3:
            has_distinctive_literal = True
    return has_distinctive_literal


def route_existence_verdict(url: str, producer_routes) -> str:
    """`match` | `mismatch` | `absent` for one consumer call `url` against the
    producer's served route paths. Verb-agnostic by design (a path served under
    a different method is still a route that EXISTS — method skew is a weaker,
    separate signal we do not fire on here). Pure; never raises.

    Provenance gates the suffix-fold. A producer route may arrive from the spec's
    own DIFF (a `{"rel": True}` route — the C# extractor emits it RELATIVE when the
    controller `[Route]` prefix is an unchanged context line OUTSIDE the hunk) or
    from the ATLAS (always the FULL indexed path, e.g. `GET /api/v1/courses/{id}`).
    Only a diff-sourced (`rel`) route is eligible for the shorter-suffix fold; an
    atlas route is already full, so a shorter atlas path that merely happens to be
    a suffix is a GENUINELY different endpoint (a real 404) and MUST stay a
    mismatch — never silently folded. A bare string, or a dict without `rel`, is
    NOT rel-eligible (conservative: never over-fold on unknown provenance)."""
    ckey = _resource_key(url)
    if not ckey:
        return "absent"  # bare base/root — nothing to check
    pkeys = []
    praw = []  # RAW producer paths (un-folded) — for param unification
    rel_pkeys = []  # only diff-sourced (relative-capable) routes may suffix-fold
    for p in (producer_routes or []):
        if isinstance(p, dict):
            path = p.get("path")
            rel = bool(p.get("rel"))
        else:
            path, rel = str(p), False
        k = _resource_key(path or "")
        pkeys.append(k)
        praw.append(path or "")
        if rel:
            rel_pkeys.append(k)
    if ckey in pkeys:
        return "match"
    # A producer route extracted RELATIVE (controller [Route] prefix outside the
    # diff hunk) is a trailing suffix of the consumer's full path — the SAME route.
    # Fold it exactly like the conformance matcher does, so a correctly-built
    # cross-project endpoint is never a FALSE route_not_served. Restricted to
    # rel-sourced routes so a shorter ATLAS (full-path) route stays a real mismatch.
    if any(_controller_prefix_suffix_match(ckey, pk) for pk in rel_pkeys):
        return "match"
    # A consumer literal that aligns with a DECLARED producer `{param}` at the
    # same depth resolves to that handler (e.g. a hardcoded id slug
    # `/admin/models/<slug>` the id-fold can't catch) — a real route, not a 404.
    # Uses RAW producer paths so an id-shaped LITERAL the producer serves
    # (`/users/me`) and an all-param catch-all (`/{id}`) can't absorb.
    if any(_param_unifies(url, pr) for pr in praw):
        return "match"
    # No exact resource-path match. Does the consumer's distinctive resource
    # appear ANYWHERE on the producer? If yes → the resource exists but not at
    # the called path (404 risk) → MISMATCH. If no → genuinely-absent → SILENT.
    cdist = _distinctive(_strip_base(_segments(url)))
    if not cdist:
        return "absent"
    for pk in pkeys:
        if cdist & set(pk.split("/")):
            return "mismatch"
    return "absent"



# -- contract-unresolved-info (2026-11-18) ------------------------------------------
# A front call whose BASE URL the extractor could not resolve (`${this.baseUrl}/sessions`,
# `apiBase + '/sessions'`) only tells us its TAIL. When that tail is a trailing
# suffix of a route a producer really serves (/api/advisor/sessions), the call
# most likely reaches it — we just can't prove it. That is UNKNOWN (info), never
# route_not_served: on the Example «Advisor» request five such calls became
# "Shared API — ? calls GET /sessions, no service serves it" blockers while
# Backend v1 served every one of them under /api/advisor.
def unresolved_enabled() -> bool:
    return True


def base_unresolved(url: str, raw_snippet: str = "") -> bool:
    """Did the call's URL start with a base we could not resolve? (the url itself
    keeps an interpolation / identifier head, or the source snippet glues a
    variable / interpolation in front of the literal path)."""
    u = str(url or "").strip()
    if u.startswith(("${", "{", "+")) or re.match(r"^[A-Za-z_$][\w$.]*\s*\+", u):
        return True
    snip = str(raw_snippet or "")
    if not snip or not u:
        return False
    tail = u.split("?")[0]
    i = snip.find(tail)
    if i < 0:
        segs = [s for s in tail.split("/") if s and not s.startswith(("{", ":"))]
        i = snip.find("/" + segs[0]) if segs else -1
    if i <= 0:
        return False
    head = snip[:i].rstrip()
    return head.endswith(("}", "+")) or bool(re.search(r"$\{[^}]*\}\s*$", head))


def consumer_tail_of_served(url: str, producer_routes) -> bool:
    """The consumer key is a strictly-shorter trailing suffix (with a distinctive
    segment) of a served route — the reverse of _controller_prefix_suffix_match."""
    raw = _segments(url)
    if raw and _is_base_seg(raw[0]):
        # the literal itself starts at the API root (/v1/tickets, /api/x): the unresolved base is
        # only scheme+host, so a shorter path IS the real call — TICKET-404 stays a mismatch
        return False
    ckey = _resource_key(url)
    cs = [s for s in ckey.split("/") if s]
    if not cs or not any(s != "{}" and not _is_base_seg(s) and len(s) >= 3 for s in cs):
        return False
    for p in (producer_routes or []):
        path = p.get("path") if isinstance(p, dict) else str(p)
        ps = [s for s in _resource_key(path or "").split("/") if s]
        if len(ps) > len(cs) and ps[-len(cs):] == cs:
            return True
    return False



def unresolved_call(fact, url: str, pooled, tag: str, out: dict, diff_files: dict | None = None) -> bool:
    """route pass: a 'mismatch' whose call base is unresolved and whose tail a producer
    serves is UNKNOWN (recorded in out["unresolved"]), not route_not_served."""
    try:
        from v2.contracts import call_fields as _cfj  # noqa: PLC0415 — contract-base-join
        for full in _cfj.joined_call_paths(diff_files or {}, getattr(fact, "method", "") or "", url):
            if route_existence_verdict(full, pooled) == "match":
                out.setdefault("resolved_base", [])
                if tag not in out["resolved_base"]:
                    out["resolved_base"].append(f"{tag} -> {full}")
                return True
        if not (unresolved_enabled() and consumer_tail_of_served(url, pooled)):
            return False
        if not base_unresolved(url, getattr(fact, "raw_snippet", "") or ""):
            # a prettier-wrapped call keeps only "this.http.get<T>(" in the snippet: read the call itself
            from v2.contracts import call_fields as _cf  # noqa: PLC0415
            if not _cf.call_base_unknown(diff_files or {}, getattr(fact, "method", "") or "", url):
                return False
        out.setdefault("unresolved", [])
        if tag not in out["unresolved"]:
            out["unresolved"].append(tag)
        return True
    except Exception as _swallowed:  # noqa: BLE001
        __import__("observability.logging", fromlist=["get_logger"]).get_logger("v2.contracts.route_existence").debug("best_effort_default", error=type(_swallowed).__name__)
        return False

def route_fresh(route: dict, *, ttl_hours: int = 72, now_ts: float | None = None) -> bool:
    """Whether a producer route row from the atlas is fresh enough to be trusted
    as EVIDENCE-OF-ABSENCE. `producer_routes_for` emits `indexed_at` but no
    `fresh` flag; a stale row must NOT count (stale absence would masquerade as
    invention — I1). now_ts is injected (callers pass time.time()); no wall-clock
    read here. A row with no timestamp is treated as NOT fresh (conservative)."""
    if now_ts is None:
        return False
    ts = route.get("indexed_at") if isinstance(route, dict) else None
    if ts is None:
        return False
    try:
        val = ts.timestamp() if hasattr(ts, "timestamp") else float(ts)
    except Exception as _ts_err:  # noqa: BLE001
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("route_existence").debug(
            "route_fresh_bad_ts", error=str(_ts_err)[:80])
        return False
    return (now_ts - val) <= ttl_hours * 3600


def matching_resource_routes(url: str, producer_routes) -> list:
    """The producer route PATHS that serve the SAME distinctive resource as the
    consumer call `url` (e.g. `tickets`, `offers`) but at a DIFFERENT path — the
    real routes to offer the consumer in a realign directive when the verdict is
    `mismatch`. Original path strings, deduped by resource-key, capped. Pure (only
    string ops on the same helpers as the verdict) — guards non-str input up front
    rather than swallowing, so it never raises on realistic input."""
    if not isinstance(url, str) or not url:
        return []
    cdist = _distinctive(_strip_base(_segments(url)))
    ckey = _resource_key(url)
    if not cdist:
        return []
    scored: list = []
    seen: set = set()
    for p in (producer_routes or []):
        path = p.get("path") if isinstance(p, dict) else str(p)
        if not path or not isinstance(path, str):
            continue
        segs = _strip_base(_segments(path))
        rkey = "/".join(segs)
        if rkey == ckey:  # exact resource-path match is not a mismatch — skip
            continue
        overlap = len(cdist & set(segs))
        if overlap and rkey and rkey not in seen:
            seen.add(rkey)
            scored.append((overlap, path))
    # Most-specific first (highest distinctive-segment overlap) so the model is
    # offered the closest real route, not an arbitrary same-resource one — reduces
    # realigning to an existing-but-wrong route. Cap to keep the directive tight.
    scored.sort(key=lambda t: -t[0])
    return [path for _o, path in scored][:8]


__all__ = [
    "route_existence_verdict", "route_fresh", "matching_resource_routes",
    "_resource_key", "_segments",
]
