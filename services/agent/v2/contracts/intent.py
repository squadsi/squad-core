"""v2/contracts/intent.py — is a declared contract endpoint one THIS spec builds?

The gap (2026-09-05, every National Day Offer contract): `_ground_contracts`
only recognised an endpoint as intentionally NEW when a `coverage[]` row with
status=missing named the producer todo by EXACT title. Any other route the spec
was about to build — a new action on an existing controller, a todo whose title
differed from the coverage row by a word — was classified `invented` (atlas has
fresh routes, none match), and in one case (spec_ad54d29ea) the path was then
silently REWRITTEN onto an unrelated existing route by last-segment match
(`/api/national-day-offer/courses` → `/api/courses/courses`).

This module answers, from EXPLICIT evidence only, "does the producer todo of
this spec create the declared endpoint?":
  1. a coverage row (status missing/partial/broken) names the producer todo —
     exact OR normalised title match;
  2. the producer todo's own text (title / description / done_when) names the
     declared path (or its static prefix);
  3. the producer todo's title carries a creation verb AND names the resource
     the path is about (all slug tokens present as words);
  4. the declared path's RESOURCE already exists in the producer project's
     routes (a known controller/prefix) while the exact action does not — a
     new/changed action on a known resource, never a graft target.
Pure, deterministic, never raises. Grounding stays advisory (never blocks).
"""
from __future__ import annotations

import re
from typing import Any, Optional

from observability.logging import get_logger
from v2.contracts.resolve import _cmp_key, _resource_segments

_log = get_logger("squadcode.contracts.intent")

_CREATION_VERB_RE = re.compile(
    r"\b(add|create|new|introduce|expose|implement|build|register|provide)\b", re.I)
_NONWORD_RE = re.compile(r"[^a-z0-9]+")


def _norm(s: Any) -> str:
    return _NONWORD_RE.sub(" ", str(s or "").lower()).strip()


def _tokens(s: Any) -> set[str]:
    return {t for t in _norm(s).split() if t}


def _static_segments(path: str) -> list[str]:
    key = _cmp_key(path or "")
    return [s for s in key.strip("/").split("/") if s and s != "{p}"]


def _slug_tokens(seg: str) -> set[str]:
    # `national-day-offer` → {national, day, offer}; `NationalDayOffer` (camel)
    # → {national, day, offer}
    seg = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", seg or "")
    return _tokens(seg)


def _todo_title(todo: Any) -> str:
    """Title in the raw OR hardened todo shape (`title` moves into `data`)."""
    if not isinstance(todo, dict):
        return ""
    data = todo.get("data") if isinstance(todo.get("data"), dict) else {}
    return str(todo.get("title") or data.get("title") or "")


def _todo_text(todo: Any) -> str:
    if not isinstance(todo, dict):
        return ""
    data = todo.get("data") if isinstance(todo.get("data"), dict) else {}
    parts = [_todo_title(todo), todo.get("description"), todo.get("done_when"),
             todo.get("acceptance"), data.get("done_when"), data.get("description")]
    return "\n".join(str(p) for p in parts if p)


def coverage_names_todo(coverage: Optional[list], todo_title: str,
                        todo_id: str = "") -> bool:
    """A non-complete coverage row whose `addressed_by_todo` is this todo (exact
    or normalised title match, or the preferred `addressed_by_todo_id`) — the
    spec itself says the todo BUILDS the component."""
    want = _norm(todo_title)
    for cov in (coverage or []):
        if not isinstance(cov, dict):
            continue
        if str(cov.get("status") or "") not in ("missing", "partial", "broken"):
            continue
        if todo_id and str(cov.get("addressed_by_todo_id") or "") == str(todo_id):
            return True
        got = _norm(cov.get("addressed_by_todo"))
        # Exact or token-set equality ONLY (2026-09-06 refutation): the old
        # substring rule credited 'Offer endpoint' to 'Offer endpoint docs page'
        # → sibling_creates=True → the invented-endpoint repair was skipped.
        # `addressed_by_todo_id` (above) stays the fuzzy-tolerant path.
        if want and got and (got == want or _tokens(got) == _tokens(want)):
            return True
    return False


def todo_names_path(todo: Any, path: str) -> bool:
    """The todo's own text names the declared path (or its static prefix of
    ≥2 segments) — explicit evidence it is building that route."""
    text = str(_todo_text(todo) or "").lower()
    if not text:
        return False
    segs = _static_segments(path)
    if not segs:
        return False
    full = "/" + "/".join(segs)
    if full in text.replace("\\", "/"):
        return True
    if len(segs) >= 2 and ("/" + "/".join(segs[:2])) in text:
        return True
    return False


def todo_creates_resource(todo: Any, path: str) -> bool:
    """Creation verb in the TITLE + every token of the path's resource slug
    present in the todo text ("Add National Day offer admin endpoints" for
    `/v1/national-day-offer`)."""
    if not isinstance(todo, dict):
        return False
    if not _CREATION_VERB_RE.search(_todo_title(todo)):
        return False
    text_tokens = _tokens(_todo_text(todo))
    resources = _resource_segments(_cmp_key(path or ""))
    if not resources:
        return False
    for seg in resources:
        toks = _slug_tokens(seg)
        if toks and toks <= text_tokens:
            return True
    return False


def _res_key(seg: str) -> str:
    return re.sub(r"[-_\s]", "", (seg or "").lower())


def resource_known_in_routes(path: str, producer_routes: Optional[list]) -> Optional[str]:
    """The declared path's resource already exists in the producer project's
    routes (`/api/NationalDayOffer/bundle-offer` makes `national-day-offer` a
    KNOWN resource) → the declared endpoint is a new/changed ACTION on it, not
    an invention, and never a graft target on some other resource. Returns the
    matching route segment, else None. A resource that appears only as the
    LAST segment of routes (an action name like `register`) does not count —
    that is the wrong-method-graft shape (spec_3eb1b632) which must still
    repair onto its real route."""
    segs = _static_segments(path)
    if not segs:
        return None
    parents = {_res_key(s) for s in _resource_segments("/" + "/".join(segs[:-1]))}
    last = _res_key(segs[-1]) if segs[-1] not in ("api", "rest") else ""
    for r in (producer_routes or []):
        rp = r.get("path") if isinstance(r, dict) else None
        if not rp or (isinstance(r, dict) and r.get("fresh") is False):
            continue
        rsegs = _static_segments(str(rp))
        if not rsegs:
            continue
        r_parents = {_res_key(s) for s in rsegs[:-1]}
        if parents & r_parents:
            return next(iter(parents & r_parents))
        # the declared path IS the resource root (POST /v1/national-day-offer):
        # count it known only when the route uses it as a PARENT segment.
        if last and last in r_parents:
            return last
    return None


_BASE_SEG_RE = re.compile(r"^(api|rest|public|internal|v\d+(\.\d+)*)$", re.IGNORECASE)


def _folded_route_key(path: str) -> tuple:
    """The declared path's resource-segment template with leading API base/
    version tokens (api, v1, rest…) folded off, so `/Users/activatet/{userId}`
    and the atlas' full `api/users/activatet/{id}` compare EQUAL. Params already
    dropped by `_static_segments`; each segment lowercased/de-separated."""
    segs = [_res_key(s) for s in _static_segments(path)]
    i = 0
    while i < len(segs) and _BASE_SEG_RE.match(segs[i]):
        i += 1
    return tuple(segs[i:])


def exact_producer_route_exists(path: str, producer_routes: Optional[list],
                                *, method: Optional[str] = None,
                                require_method: bool = False) -> bool:
    """True when a FRESH producer route serves the SAME resource-path template as
    `path` (base/version-folded) — i.e. the EXACT route already EXISTS on the
    server. Distinct from `resource_known_in_routes`, which fires when only the
    parent RESOURCE is known: an existing EXACT route is not a new action to
    suppress grounding for — it is a MODIFIED route whose real method is
    authoritative (server sovereignty). Pure; never raises.

    Method handling (2026-10-01, fable FN-B/FN-param): grounding callers pass
    neither `method` nor `require_method` → VERB-AGNOSTIC as before (a path served
    under any method is a modified route whose real verb is authoritative). A
    SAFETY-GATE caller (producer_completeness) passes `require_method=True` + the
    contract `method`: the suppression must be at least as strict as `_built`, so
    a row matches ONLY when its method AGREES (shared `routes_agree` rule — the
    row method is the extracted side, so an `ANY`/unknown verb is a wildcard) AND
    its param-inclusive segment shape matches (list `/orders` vs item
    `/orders/{id}` are different routes). Otherwise a `POST /x` contract would be
    falsely suppressed by an existing `GET /x` (405) or by a list/item sibling."""
    d = _folded_route_key(path)
    if not d:
        return False
    want_shape = _param_shape_key(path) if require_method else None
    for r in (producer_routes or []):
        if not isinstance(r, dict) or r.get("fresh") is False:
            continue
        rp = r.get("path")
        if not rp or _folded_route_key(str(rp)) != d:
            continue
        if require_method:
            if not _method_agrees(method, r.get("method")):
                continue
            if want_shape is not None and _param_shape_key(str(rp)) != want_shape:
                continue
        return True
    return False


def _method_agrees(contract_method: Optional[str], row_method: Any) -> bool:
    """Method equality for safety-gate suppression, using the SAME rule
    `route_lock._routes_agree`/`resolve.routes_agree` apply: upper-cased
    equality, with the EXTRACTED/atlas side's `ANY` (framework that names no verb
    at the registration site) treated as a wildcard. A missing contract method is
    treated as unknown → NOT agreeing (fail-safe toward flagging)."""
    from v2.contracts.resolve import ANY_METHOD  # noqa: PLC0415
    cm = (contract_method or "").upper()
    if not cm:
        return False
    rm = (str(row_method or "")).upper()
    return rm == cm or rm == ANY_METHOD


def _param_shape_key(path: str) -> str:
    """Param-inclusive resource-segment key (KEEPS `{}` segments) so a list route
    (`GET /orders`) and an item route (`GET /orders/{id}`) do NOT fold together.
    Reuses `route_existence`'s segment normalization (base/version stripped,
    id-ish segments → `{}`). Empty on any failure → caller still allows the
    base-fold path match (shape-check only TIGHTENS, never loosens)."""
    try:
        from v2.contracts.route_existence import _resource_key  # noqa: PLC0415
        return _resource_key(path)
    except Exception as e:  # noqa: BLE001
        _log.debug("param_shape_key_failed", err=type(e).__name__,
                   path=str(path or "")[:80])
        return ""


def producer_creates_endpoint(*, todos: Optional[list], coverage: Optional[list],
                              producer: Any, path: str,
                              producer_routes: Optional[list] = None) -> str:
    """The reason (non-empty string) when the producer todo of THIS spec builds
    the declared endpoint, else ''. Evaluated cheapest-first."""
    try:
        # Server sovereignty (gate ALL reasons): an endpoint whose EXACT route
        # already EXISTS on the producer is MODIFIED, not created — never suppress
        # grounding for it, or a model's guessed verb (POST on an existing GET)
        # survives and producer_completeness demands the absent verb → redo→0-files
        # →exhaust→spec fails (live spec_ab9c3b6c 2026-09-17: POST /Users/activatet/
        # {} vs real GET). This holds whichever heuristic below would fire — a todo
        # that names/creates/covers an EXISTING route is still modifying it, and its
        # real method is authoritative. (A param-position fold false-positive here is
        # harmless: grounding then uses base-fold EQUALITY, which won't bind a
        # different-shape route, so the declared endpoint is simply kept.)
        if exact_producer_route_exists(path, producer_routes):
            return ""
        pidx = producer.get("todo_idx") if isinstance(producer, dict) else None
        todo = None
        if isinstance(pidx, int) and not isinstance(pidx, bool) \
                and isinstance(todos, list) and 0 <= pidx < len(todos):
            todo = todos[pidx]
        if isinstance(todo, dict):
            if coverage_names_todo(coverage, _todo_title(todo), str(todo.get("id") or "")):
                return "coverage_names_producer_todo"
            if todo_names_path(todo, path):
                return "producer_todo_names_path"
            if todo_creates_resource(todo, path):
                return "producer_todo_creates_resource"
        known = resource_known_in_routes(path, producer_routes)
        if known:
            return f"resource_known:{known}"
        return ""
    except Exception as e:  # noqa: BLE001
        _log.warning("contract_intent_check_failed", err=type(e).__name__,
                     path=str(path or "")[:80])
        return ""


__all__ = ["producer_creates_endpoint", "coverage_names_todo", "todo_names_path",
           "todo_creates_resource", "resource_known_in_routes",
           "exact_producer_route_exists"]
