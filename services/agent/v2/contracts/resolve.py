"""Contract endpoint GROUNDING — the API-treaty resolver (2026-06-28).

An endpoint is not invented, it is OBSERVED. The producer's code already
declares it, the consumer's code already expects it, or the project's
conventions imply it. Only with NO fresh evidence is it a guess. So the
contract endpoint is a RESOLUTION over a precedence ladder, with the
server as sovereign — EXCEPT when the spec's own purpose is to change the
interface, where the spec is sovereign.

    0. INTENDED_CHANGE  the todo CREATES/RENAMES this endpoint → spec wins
    1. BOTH_AGREE       producer route ≡ consumer call (template-aware)
    2. PRODUCER_ROUTE   the backend already serves it (server sovereign)
    3. CONSUMER_CALL    the frontend already calls it
    4. (CONVENTION)     method from the REST verb only — no path engine
    5. MODEL_GUESS      today's behavior, untouched

FRESHNESS: stale evidence is worse than a fresh guess. The caller tags
each evidence item `fresh`; a non-fresh item is IGNORED for rungs 1–3
(demoted below rung 5), never used to ground.

NET-NEW-IN-SPEC: when a sibling todo in THIS spec creates the producer
route, atlas describing a route a sibling is rewriting is ANTI-evidence —
grounding is suppressed and the declared guess is kept.

CASING: comparison is case-insensitive + template-folded, but the OUTPUT
path preserves the real casing of the evidence (a route is `/v1/filterCourses`,
never the lowercased compare key).

SAFETY (ممنوع الفشل — structural): this module is pure and NEVER blocks.
It returns a Resolution; it never raises and never decides a task fails.
Grounding only adjusts the contract's endpoint before the lock. Whether a
downstream gate may ever *enforce* is a separate decision allowed ONLY for
rung-1 BOTH_AGREE with fresh, HEAD-bound evidence — not here.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional


@dataclass
class Resolution:
    method: str
    path: str
    source: str            # intended_change|both_agree|producer_route|consumer_call|model_guess
    confidence: str         # high|medium|low
    evidence_fresh: bool = True
    conflict: bool = False   # producer != consumer (both fresh) — pre-existing drift
    note: str = ""
    changed: bool = False    # moved off the declared endpoint?

    def as_dict(self) -> dict:
        return {
            "method": self.method, "path": self.path, "source": self.source,
            "confidence": self.confidence, "evidence_fresh": self.evidence_fresh,
            "conflict": self.conflict, "changed": self.changed, "note": self.note,
        }


# ── path helpers ───────────────────────────────────────────────────────
def _strip_base(s: str) -> str:
    """Drop a leading base-URL interpolation (`${baseUrl}`, `{{api}}`) and
    a scheme://host, leaving the route path. Case-preserving."""
    s = (s or "").strip()
    s = re.sub(r"#\{[^}]*\}", "{p}", s)          # Ruby interpolation is NOT a fragment
    s = re.sub(r"^\$\{[^}]*\}", "", s)
    s = re.sub(r"^\{\{[^}]*\}\}", "", s)
    s = re.sub(r"^\{p\}", "", s)
    if "://" in s:
        s = s.split("://", 1)[1]
        s = s[s.find("/"):] if "/" in s else "/"
    elif re.match(r"^/?https?:/[^/]", s, re.I):        # a collapsed `/https:/host/x`
        s = s.split(":/", 1)[1]
        s = s[s.find("/"):] if "/" in s else "/"
    for sep in ("?", "#"):
        if sep in s:
            s = s.split(sep, 1)[0]
    if len(s) > 1 and s.endswith("/"):
        s = s[:-1]
    return s


def _clean_path(url: str) -> str:
    """Readable route path for OUTPUT (case-preserved): strip base/host/
    query; fold `${id}`/`{{id}}` interpolations to `{id}`."""
    s = _strip_base(url)
    s = re.sub(r"\$\{([^}]*)\}", lambda m: "{" + (m.group(1).split(".")[-1].strip() or "param") + "}", s)
    s = re.sub(r"\{\{([^}]*)\}\}", lambda m: "{" + (m.group(1).split(".")[-1].strip() or "param") + "}", s)
    if not s.startswith("/"):
        s = "/" + s
    return s


def _cmp_key(url: str) -> str:
    """Case-insensitive, template-folded comparison key: strip base/host/
    query, fold every param / `${var}` / concrete-id segment to `{p}`,
    lowercase. Used ONLY for matching, never for output."""
    s = _strip_base(url).lower()
    s = re.sub(r"\$\{[^}]*\}", "{p}", s)
    s = re.sub(r"#\{[^}]*\}", "{p}", s)          # Ruby interpolation
    s = re.sub(r"\{\{[^}]*\}\}", "{p}", s)
    # `\}+`: a legacy extractor could emit `{id{int}}` (a C# `{id:int}` run
    # through the Express `:x`→`{x}` sub, 2026-09-06 spec_274c27704); fold the
    # whole nested token — never leave a stray `}` that defeats agreement.
    s = re.sub(r"\{[^}]+\}+", "{p}", s)
    parts = []
    for seg in s.split("/"):
        if seg and (seg.isdigit() or re.fullmatch(r"[0-9a-f]{8,}", seg)
                    or re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", seg)
                    or re.fullmatch(r":[a-z_][a-z0-9_]*\??", seg)):   # Express `:id`, atlas-shaped
            parts.append("{p}")
        else:
            parts.append(seg)
    s = "/".join(parts)
    if not s.startswith("/"):
        s = "/" + s
    return s


_VERSION_SEG_RE = re.compile(r"v\d+(?:\.\d+)*")   # v1 · v2 · v1.0 · v2.1.3
_VERSION_TEMPLATES = ("v{p}", "{p}")               # `v{version:apiVersion}` · `{version}`


def _segs_match(a: str, b: str) -> bool:
    """One folded segment against another: equal, or an API-version template
    (`v{p}` from `v{version:apiVersion}`, or a bare `{p}` from `{version}`)
    against a concrete version segment — DOTTED too (`v1.0`). 2026-09-06
    per-todo-gates audit: `api/v{version:apiVersion}/x` vs the consumer's
    `/api/v1.0/x` read as different routes, and a `[Route("api/{version}/x")]`
    template never matched `v1`."""
    if a == b:
        return True
    return (a in _VERSION_TEMPLATES and bool(_VERSION_SEG_RE.fullmatch(b))) or \
           (b in _VERSION_TEMPLATES and bool(_VERSION_SEG_RE.fullmatch(a)))


def _last_segment(cmp_key: str) -> str:
    segs = [s for s in cmp_key.strip("/").split("/") if s and s != "{p}"]
    return segs[-1] if segs else ""


def is_param_only_path(url: str) -> bool:
    """True when an extracted path carries NO static segment — every segment is
    a folded param/interpolation (`/{p}`, `/${id}`, `/`) or the path is empty.
    Such a fact names no route (2026-09-05 spec_66215abea: the consumer's
    `${base}/${id}` collapsed to a bare param and route_lock judged the todo on
    it → a false "route does NOT match the contract" that burned the last
    attempt). Pure, never raises."""
    key = _cmp_key(str(url or ""))
    return not any(seg and seg != "{p}" for seg in key.strip("/").split("/"))


def paths_agree(p1: str, p2: str) -> bool:
    """Paths agree up to a CONTROLLER-PREFIX difference (method-independent):
    equal after folding, or one is a trailing-segment suffix of the other. A
    C# route extracted without its class-level `[Route]` prefix is the SAME
    endpoint as the full path; a different action is not a suffix."""
    a = [s for s in _cmp_key(p1 or "").split("/") if s]
    b = [s for s in _cmp_key(p2 or "").split("/") if s]
    if len(a) == len(b) and all(_segs_match(x, y) for x, y in zip(a, b)):
        return True
    short, long = (a, b) if len(a) <= len(b) else (b, a)
    if not short:
        return False
    # A suffix made ONLY of params/version tokens names no route: `/{p}` or
    # `/v{p}/{p}` agreeing with everything is how a prefix-lost `[HttpGet]`
    # fact "built" every contract (2026-09-06 extractor audit, probes B6/E9b).
    if all(x == "{p}" or x == "v{p}" for x in short):
        return False
    tail = long[-len(short):]
    return all(_segs_match(x, y) for x, y in zip(short, tail))


# A producer fact whose framework does not name the verb at the registration
# site (Django `path(...)` → the view decides; Go `http.HandleFunc`). Only
# PRODUCER extractors emit it; a consumer call always names its verb, and a
# contract must declare a real method — so the wildcard applies to the
# extracted side (m2) of `routes_agree` only, never to the declared side.
ANY_METHOD = "ANY"


def routes_agree(m1: str, p1: str, m2: str, p2: str) -> bool:
    """Method-equal AND `paths_agree` — the ONE agreement rule every contract
    gate (route_lock, producer_completeness, feedforward, finalize verifier)
    shares, so no layer can call the same code "violated" that another calls
    "holds". `(m1, p1)` is the DECLARED route (contract / lock / plan), `(m2,
    p2)` the EXTRACTED producer fact: an `ANY` method on the extracted side is
    a wildcard (2026-09-06, Django urlpatterns); on the declared side it is
    just a method that matches nothing but itself."""
    a, b = (m1 or "").upper(), (m2 or "").upper()
    if a != b and b != ANY_METHOD:
        return False
    return paths_agree(p1, p2)


def _resource_key(seg: str) -> str:
    """Casing/separator-insensitive resource token: `NationalDayOffer`,
    `national-day-offer` and `national_day_offer` are the same resource."""
    return re.sub(r"[-_\s]", "", (seg or "").lower())


def is_related_drift(canonical: tuple, method: str, url: str) -> bool:
    """CONSUMER-side drift evidence: the emitted call is ABOUT the contract's
    endpoint but does not agree with it. A consumer legitimately calls many
    endpoints; an unrelated call is not evidence it drifted from THIS one.
      • same path (suffix-tolerant), different method  → method drift
      • same method, similar/shared resource, different path → path drift
    Anything else (different resource AND different method, or a param-only
    path) is NOT drift. Pure string work on str-coerced inputs — never raises."""
    cm, cp = str(canonical[0] or "").upper(), str(canonical[1] or "")
    method, url = str(method or ""), str(url or "")
    if is_param_only_path(url):
        return False
    if routes_agree(cm, cp, method, url):
        return False
    if paths_agree(cp, url):
        return True                      # same route, wrong verb
    if method.upper() != cm:
        return False                     # different route AND verb
    ck, ek = _cmp_key(cp), _cmp_key(url)
    if _related(ck, ek):
        return True                      # typo / near-miss on the action
    # NO "same resource, different action" bucket (2026-09-06 per-todo-gates
    # audit): a consumer that calls `GET /national-day-offer/list` while the
    # contract is `GET /national-day-offer/current` is calling a legitimate
    # SIBLING action, not drifting from this one — the shared-resource rule
    # flagged it and burned a re-do. Only near-miss evidence on the ACTION
    # segment remains: same path / wrong verb (above), last-segment
    # containment (`_related`), or a difflib ratio >= 0.8 on the last static
    # segment (the `authenticatea-otp` typo class).
    la, lb = _last_segment(ck), _last_segment(ek)
    if la and lb:
        from difflib import SequenceMatcher  # noqa: PLC0415
        return SequenceMatcher(None, la, lb).ratio() >= 0.8
    return False


def _related(a_key: str, b_key: str) -> bool:
    """Same resource: equal last segment or one contains the other
    (singular/plural, `filter`↔`filtercourses`)."""
    la, lb = _last_segment(a_key), _last_segment(b_key)
    if not la or not lb:
        return False
    return la == lb or la in lb or lb in la


# Generic, resource-agnostic path tokens. When an invented endpoint's LAST
# segment is one of these, sharing it with an existing route is NOT evidence
# the model meant that route — every resource has a `.../validate`,
# `.../apply`, `.../create`, and every area has its own `.../settings`,
# `.../config`. repair_invented_endpoint therefore refuses to graft across
# resources on a generic-token-only match: prod spec_7f9dae98 (2026-07-06)
# declared `/api/coupons/validate` (a NEW feature) and the repair rewrote it to
# the sole same-verb route `/api/scorm/settings/validate` — a wholly-unrelated
# resource. Sibling class (spec_0e908e6f, 2026-07-13): a "support-team settings"
# contract grounded onto the real-but-unrelated `/api/scorm/settings` purely
# because both end in the generic NOUN `settings`; the executor rightly ignored
# the wrong route and built `ticketsupportteam`, so the two sides diverged. A
# genuinely-new feature endpoint whose resource appears nowhere in the atlas
# must be KEPT (absence != invention; the executor creates it), honouring the
# resolver's I1-safe doctrine that absence never turns an endpoint into a ghost.
_GENERIC_PATH_VERBS = frozenset({
    # CRUD / utility verbs
    "validate", "apply", "create", "update", "delete", "remove", "save",
    "get", "list", "add", "edit", "index", "search", "filter", "check",
    "verify", "confirm", "fetch", "load", "submit", "cancel", "send",
    "all", "detail", "view", "show",
    # Generic nouns that name an AREA, not a resource — every feature has its
    # own settings/config/list, so a shared one is not evidence of the same
    # endpoint (spec_0e908e6f: scorm `settings` != support-team `settings`).
    "settings", "setting", "config", "configuration", "configs", "options",
    "option", "preferences", "preference", "prefs", "data", "info",
    "information", "details", "management", "manage", "items", "item",
    "page", "pages", "screen", "form", "general",
})

# Path segments that never identify a resource — version/api scaffolding.
_NONRESOURCE_PREFIXES = frozenset({"api", "rest", "v1", "v2", "v3", "v4"})


def _resource_segments(cmp_key: str) -> set:
    """Distinctive (resource-noun) segments of a comparison key: drop empty
    segments, folded ids (`{p}`), version/api prefixes, and generic CRUD/
    utility verbs. What remains identifies the RESOURCE — the part that must
    overlap before a same-generic-verb route counts as the same endpoint."""
    out = set()
    for seg in (cmp_key or "").strip("/").split("/"):
        if not seg or seg == "{p}":
            continue
        if seg in _NONRESOURCE_PREFIXES or seg in _GENERIC_PATH_VERBS:
            continue
        out.add(seg)
    return out


def collapse_param_children(routes) -> set:
    """Collapse a route set so a SUBTREE root and the synthetic `/{p}` child an
    extractor emits beside it count as ONE registration (Go
    `mux.HandleFunc("/x/", h)` → `/x` + `/x/{p}`). Without this a producer that
    registered a single subtree looked like TWO routes and the lone-route
    re-pin refused it (2026-09-06 skeptic). Pure; never raises."""
    out = {(str(m or "").upper(), str(p or "")) for (m, p) in (routes or ())}
    return {(m, p) for (m, p) in out
            if not (p.endswith("/{p}") and (m, p[:-len("/{p}")]) in out)}


def resources_overlap(p1: str, p2: str) -> bool:
    """Do two paths name a shared RESOURCE segment (`_resource_segments` on
    the comparison keys — prefixes, params and generic verbs dropped)?
    `/api/offers/current` vs `/api/offers/live` → True; vs `/api/health` →
    False. Pure string work on str-coerced inputs."""
    a = {_resource_key(x) for x in _resource_segments(_cmp_key(str(p1 or "")))}
    b = {_resource_key(x) for x in _resource_segments(_cmp_key(str(p2 or "")))}
    return bool(a and b and (a & b))


# Evidence row: (METHOD, clean_path_for_output, cmp_key)
def _rows(items, path_key) -> list:
    out = []
    for it in (items or []):
        if not isinstance(it, dict):
            continue
        if not it.get("fresh", True):
            continue
        m = str(it.get("method") or "").upper()
        raw = str(it.get(path_key) or "")
        if not m or not raw:
            continue
        out.append((m, _clean_path(raw), _cmp_key(raw)))
    return out


_BASE_FOLD_SEGS = frozenset({"api", "rest", "public", "internal"})


def _base_fold(cmp_key: str) -> str:
    """Strip LEADING api/version/rest base segments from a cmp_key so a declared
    `/users/x` matches the atlas' full `/api/users/x` (a pure base-prefix skew —
    `_cmp_key` folds base-URL INTERPOLATIONS but not a literal `api` path token).
    EQUALITY after this fold — never suffix/substring — so a bare generic tail
    (`/validate`) can NOT bind a deep unrelated route (`/api/coupons/validate`);
    only the leading base scaffolding is folded, the resource path must be equal."""
    segs = [s for s in cmp_key.split("/") if s]
    i = 0
    while i < len(segs) and (segs[i] in _BASE_FOLD_SEGS or _VERSION_SEG_RE.fullmatch(segs[i])):
        i += 1
    return "/" + "/".join(segs[i:])


def _best_match(rows: list, decl_method: str, decl_key: str) -> Optional[tuple]:
    """Pick the ONE row corresponding to the declared endpoint — ONLY a
    PATH-EQUIVALENT route (the method may be the drift to fix). Grounding
    corrects method drift on the SAME resource; it must never jump to a
    DIFFERENT resource.

    Path-equivalence = EQUALITY after folding LEADING base/version tokens
    (`_base_fold`). Raw-cmp_key equality alone was STRICTER than the gates that
    consume the result: `_cmp_key` does not fold a literal `api` path segment, so
    a declared `/Users/activatet/{id}` never matched the atlas' full
    `/api/users/activatet/{id}` — grounding could not correct the verb while
    producer_completeness (which folds via `routes_agree`) matched the path and
    demanded the declared method → the model's guessed POST survived on a real GET
    → death-spiral (live spec_ab9c3b6c 2026-09-17). Folding only the leading base
    scaffolding closes exactly that skew.

    DELIBERATELY still EQUALITY, no suffix / last-segment / substring / sole-
    candidate fallback: `paths_agree`'s suffix rule (tried first) re-opened the
    generic-tail cross-resource mis-ground `/validate`→`/api/coupons/validate`
    that `repair_invented_endpoint` was hardened to REFUSE. Base-fold equality
    matches the api-prefix skew WITHOUT the suffix, so `/validate` stays
    `model_guess`; `/v1/bundle-user-order` still never binds `/api/users/user/{id}`."""
    if not rows:
        return None
    # Dedupe by (METHOD, cmp_key) BEFORE the uniqueness test — the key is
    # base-folded here (2026-09-06 audit): `/api/Users/{id}` + `/api/users/{id}`
    # (casing variants of one route) or two identical atlas rows are ONE
    # candidate, not an ambiguity that classified a REAL route as invented.
    dkey = _base_fold(decl_key)
    eq: list = []
    seen: set = set()
    for r in rows:
        rkey = _base_fold(r[2])
        if rkey == dkey and (r[0], rkey) not in seen:
            seen.add((r[0], rkey))
            eq.append(r)
    if len(eq) == 1:
        return eq[0]
    if len(eq) > 1:
        dm = (decl_method or "").upper()
        same = [r for r in eq if r[0] == dm]
        return same[0] if len(same) == 1 else None
    return None


def resolve_endpoint(
    declared: dict,
    *,
    change_intent: Optional[dict] = None,
    producer_routes: Optional[list] = None,
    consumer_calls: Optional[list] = None,
    sibling_creates: bool = False,
) -> Resolution:
    """Resolve a contract's endpoint over the precedence ladder. Pure,
    total, never raises. `declared` = the model's guess {method, path}.

    `producer_routes`: [{method, path, fresh}]  (atlas kind='endpoint')
    `consumer_calls`:  [{method, url,  fresh}]   (atlas http_calls_for)
    `change_intent`:   {method?, path}  when the todo creates/renames this
    `sibling_creates`: a sibling todo in THIS spec creates the route.
    """
    try:
        dm = str((declared or {}).get("method") or "").upper()
        dp = str((declared or {}).get("path") or "")
        dkey = _cmp_key(dp)

        # ── Rung 0: INTENDED_CHANGE — spec sovereign over an existing route.
        if change_intent and str(change_intent.get("path") or "").strip():
            m = str(change_intent.get("method") or dm or "GET").upper()
            p = _clean_path(str(change_intent["path"]))
            return Resolution(
                m, p, "intended_change", "high", True,
                note="spec sovereign: todo creates/renames endpoint",
                changed=(m != dm or _cmp_key(p) != dkey),
            )

        # ── NET-NEW-IN-SPEC: a sibling builds the route → atlas is anti-
        #    evidence. Keep the guess; never ground to a route being rewritten.
        if sibling_creates:
            return Resolution(
                dm, dp, "model_guess", "low", True,
                note="net-new in spec: sibling creates route; grounding suppressed",
            )

        pr = _rows(producer_routes, "path")
        cc = _rows(consumer_calls, "url")

        # Anchor EVERY rung to the DECLARED endpoint via _best_match.
        # Grounding only corrects drift WITHIN the contract's own endpoint
        # identity (method/path typo) — it must NEVER jump to an unrelated
        # endpoint that merely happens to exist on both sides (e.g. a shared
        # `/auth` call the frontend always makes). A naive all-pairs match
        # produced false `both_agree` like
        #   GET /v1/bundle-user-order -> POST /Account/authenticate
        # in shadow; anchoring to the declared route is the fix.
        prod_match = _best_match(pr, dm, dkey)
        cons_match = _best_match(cc, dm, dkey)

        # ── Rung 1: BOTH_AGREE — the declared endpoint's producer route AND
        #    consumer call both exist and agree with each other.
        if (prod_match and cons_match
                and prod_match[0] == cons_match[0]
                and prod_match[2] == cons_match[2]):
            pm, pclean, pkey = prod_match
            return Resolution(
                pm, pclean, "both_agree", "high", True,
                changed=(pm != dm or pkey != dkey),
            )

        # ── Rung 2: PRODUCER_ROUTE — the server is sovereign.
        if prod_match:
            pm, pclean, pkey = prod_match
            conflict = bool(cons_match) and (
                cons_match[0] != pm or cons_match[2] != pkey
            )
            return Resolution(
                pm, pclean, "producer_route", "medium", True,
                conflict=conflict, changed=(pm != dm or pkey != dkey),
            )

        # ── Rung 3: CONSUMER_CALL — the client's expectation.
        if cons_match:
            cm, cclean, ckey = cons_match
            return Resolution(
                cm, cclean, "consumer_call", "medium", True,
                changed=(cm != dm or ckey != dkey),
            )

        # ── Rung 5: MODEL_GUESS — no fresh evidence; untouched.
        return Resolution(dm, dp, "model_guess", "low", True, note="no fresh evidence")
    except Exception as e:  # noqa: BLE001 — never raise; grounding must not break gen.
        dm = str((declared or {}).get("method") or "").upper()
        dp = str((declared or {}).get("path") or "")
        return Resolution(dm, dp, "model_guess", "low", True, note=f"resolve-error:{type(e).__name__}")


# Sources whose resolution is safe to APPLY (write the grounded endpoint
# before lock). Single-source rungs apply but stay advisory; only
# `both_agree` is ever enforcement-eligible (and only with HEAD-bound
# freshness, gated elsewhere — NOT here).
APPLY_SOURCES = frozenset({"intended_change", "both_agree", "producer_route", "consumer_call"})
ENFORCE_ELIGIBLE_SOURCES = frozenset({"both_agree"})


def repair_invented_endpoint(
    declared: dict,
    *,
    producer_routes: Optional[list] = None,
    consumer_calls: Optional[list] = None,
) -> Optional[Resolution]:
    """CONSERVATIVE evidence-based repair for a declared endpoint that matches
    NO real route by exact path (an invention). If EXACTLY ONE real route
    (producer preferred, else consumer) shares the declared's LAST path
    segment, ground to it. Exact-segment + uniqueness — NOT the substring /
    all-pairs matching the resolver deliberately dropped (that mis-grounded
    `bundle-user-order`→`user`). Returns None when ambiguous or unsupported (a
    genuinely new endpoint like `.../otp/send` has no matching route → stays
    invented → the executor must create it, not graft).

    Prod spec_3eb1b632: declared `/api/auth/register` (last seg `register`) has
    exactly one producer route sharing that segment — `account/register`
    (`RegisterNewUser`); `account/register_via_mobile` (seg
    `register_via_mobile`) does NOT match, so the wrong-method graft is avoided.
    Pure, never raises. Advisory unless a caller chooses to apply it.

    METHOD (2026-09-06 audit): the result ALWAYS carries the real route's
    method — never the model's method on a grafted path (a `GET account/
    register` that no server serves is a second invention). When the graft
    target is a DIFFERENT path and it does not serve the declared method, no
    graft: the declared endpoint may be a new action, and rewriting its verb
    would silently change the treaty. A path-EQUIVALENT match is a method
    correction, not a graft, and adopts the route's method outright.
    RESOURCE: the declared path and the target must share a distinctive
    resource segment unconditionally — no cross-resource graft on any token.
    """
    try:
        decl_key = _cmp_key(str((declared or {}).get("path") or ""))
        dseg = _last_segment(decl_key)
        if not dseg:
            return None
        dm = str((declared or {}).get("method") or "").upper()
        for rows, src in ((_rows(producer_routes, "path"), "invented_repaired_producer"),
                          (_rows(consumer_calls, "url"), "invented_repaired_consumer")):
            cand = [r for r in rows if _last_segment(r[2]) == dseg]
            by_path: dict = {}                       # cmp_key → [rows] (method variants)
            for r in cand:
                by_path.setdefault(r[2], []).append(r)
            if len(by_path) != 1:
                continue                             # none, or ambiguous across paths
            _key, variants = next(iter(by_path.items()))
            # ROOT-safe evidence bar (2026-07-06, unconditional since 2026-09-06):
            # a shared token is NOT evidence the model meant this route unless a
            # distinctive RESOURCE segment overlaps too; otherwise the declared
            # path is a genuinely-new feature endpoint — keep it (None) so the
            # executor creates it.
            if not (_resource_segments(decl_key) & _resource_segments(_key)):
                continue
            variants = sorted(variants)              # deterministic: DB row order is not
            same = [r for r in variants if r[0] == dm]
            if same:
                m, clean, _ = same[0]
            elif _key == decl_key or not dm:
                m, clean, _ = variants[0]            # method correction on the same path
            else:
                continue                             # different path AND different verb → no graft
            return Resolution(
                m, clean, src, "medium", True, changed=True,
                note=f"invented path repaired by unique last-segment '{dseg}'",
            )
        return None
    except Exception:
        return None


def grounding_status(
    declared: dict,
    *,
    change_intent: Optional[dict] = None,
    producer_routes: Optional[list] = None,
    consumer_calls: Optional[list] = None,
    sibling_creates: bool = False,
    producer_atlas_ok: bool = True,
    consumer_atlas_ok: bool = True,
) -> str:
    """Classify a declared contract endpoint against atlas evidence — for
    OBSERVABILITY. Pure, never raises.

    `producer_atlas_ok` / `consumer_atlas_ok` (2026-09-06 audit): False when
    that side's atlas read FAILED (outage), as opposed to answering with no
    rows. Evidence is counted PER SIDE — a side that could not be read has no
    evidence, and with any side unreadable the verdict is "unverifiable",
    never "invented": the other side's non-matching rows cannot prove the
    endpoint does not exist on the side we could not see.

    The resolver deliberately only corrects method/path drift on an
    EXACTLY-matching real route; it silently keeps a WHOLLY-INVENTED path as
    `model_guess` with no alarm (prod spec_3eb1b632: the planner declared
    `/api/auth/register` while the real route is `account/register`, and the
    executor then grafted the change onto the wrong `RegisterNewUserViaMobile`
    method). This surfaces that class so it can be measured, not shipped blind.

      - "intended_new"  : the spec creates/renames this endpoint (or a sibling
                          does) → the endpoint not pre-existing is legitimate.
      - "grounded"      : resolve matched real producer/consumer evidence.
      - "invented"      : fresh PRODUCER atlas routes EXIST for the project, but
                          NONE of them matches the declared endpoint → the model
                          named an endpoint that does not exist. Highest signal.
      - "unverifiable"  : no fresh producer evidence (empty, never-indexed or
                          all-stale atlas) → can't tell. Consumer-side rows
                          alone never make a verdict.
    """
    try:
        if sibling_creates or (change_intent and str((change_intent or {}).get("path") or "").strip()):
            return "intended_new"
        res = resolve_endpoint(
            declared,
            change_intent=change_intent,
            producer_routes=producer_routes,
            consumer_calls=consumer_calls,
            sibling_creates=sibling_creates,
        )
        if res.source in APPLY_SOURCES:
            return "grounded"
        # model_guess: invented iff there WAS fresh PRODUCER evidence to match
        # against, and every side answered. Consumer calls never prove a
        # producer route is ABSENT (2026-09-06 refutation: a frontend that does
        # not yet call a brand-new backend route is the NORMAL state of a new
        # feature, and an empty/stale backend atlas made every such contract
        # `invented` → every binding layer switched off). All-stale producer
        # rows are dropped by `_rows` → unverifiable, never invented.
        if not (producer_atlas_ok and consumer_atlas_ok):
            return "unverifiable"
        has_producer_evidence = bool(_rows(producer_routes, "path"))
        return "invented" if has_producer_evidence else "unverifiable"
    except Exception:
        return "unverifiable"


__all__ = [
    "Resolution", "resolve_endpoint", "grounding_status", "repair_invented_endpoint",
    "ANY_METHOD", "is_param_only_path", "paths_agree", "routes_agree", "is_related_drift", "resources_overlap", "collapse_param_children",
    "APPLY_SOURCES", "ENFORCE_ELIGIBLE_SOURCES",
]
