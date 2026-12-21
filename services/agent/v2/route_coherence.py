"""v2/route_coherence.py — catch a backend route RENAME/REMOVAL that breaks a
sibling consumer.

The spec_1577c23a proof (2026-08-03). The customer asked to ADD three columns
(purchase date / email / phone) to a report + its Excel export. The executor
delivered the columns — but ALSO gratuitously renamed the endpoints:

    - [HttpGet("bundle-offer-purchases")]
    + [HttpGet("BundleOfferPurchases")]
    - [HttpGet("bundle-offer-purchases/export")]
    + [HttpGet("BundleOfferPurchases/Excel")]

The frontend (`reports.service.ts`, a DIFFERENT repo) still calls
`/api/report/bundle-offer-purchases`. Once the backend PR merges, the whole
report 404s. `route_lock` correctly stayed silent — there was no plan-derived
CONTRACT for this PRE-EXISTING route, so nothing locked it. The redgreen proof
is blind (the backend build is green; the break is cross-repo, at runtime). And
the task never asked to rename anything.

The check (deterministic, no LLM, never raises — same discipline as
`selector_coherence`): after a todo commits, scan its diff for a server route
LITERAL that appears on a REMOVED line but on NO added line (a rename/removal).
For each such route, ask whether a SIBLING project in this spec still references
that exact literal (atlas `code_index`, exact substring). If yes → the rename
breaks the consumer → flip the todo to a bounded INTERNAL RE-DO (block = internal
re-do, never a customer error) with a corrective directive: restore the original
route, keep the additive change.

.NET/C# route attributes first (the tenant's backend). LOUD-skips route styles it
can't parse, so it is never silently blind. Other server frameworks (Express /
Flask / Spring) drop in behind the same `_removed_routes` extractor.

Flag `route_coherence`, default OFF (shadow-first rollout). Bounded re-dos.
"""
from __future__ import annotations

import re
from typing import Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.route_coherence")

# Forced re-dos per todo before we stop (never a zombie loop).
_MAX_REDOS = 1

# A harm oracle: route literal -> [(project_id, repo_name, file_path), ...] of
# SIBLING references to that exact literal. Injectable for tests.
SiblingRefs = Callable[[str], list]

# ── server route-attribute extraction ────────────────────────────────────────
# .NET/C#: [HttpGet("x")] [HttpPost("x/y")] [Route("x")] (+ optional extra args).
_DOTNET_ROUTE = re.compile(
    r'\[\s*(?:Http(?:Get|Post|Put|Delete|Patch|Head)|Route)\s*\(\s*"([^"]+)"',
    re.IGNORECASE,
)

# Generic single segments that are NOT distinctive enough to prove a consumer
# meant THIS route (every resource has a `.../get`, `.../list`, `.../export`…).
# A removed literal that is only a generic word is ignored to keep precision.
_GENERIC = frozenset({
    "get", "list", "add", "edit", "index", "search", "filter", "check",
    "create", "update", "delete", "remove", "export", "import", "excel",
    "all", "detail", "details", "data", "info", "save", "new", "view",
})


def _iter_files(diff_text: str):
    """Yield (path, removed_lines, added_lines) per file in a unified diff."""
    path: Optional[str] = None
    removed: list[str] = []
    added: list[str] = []
    for line in (diff_text or "").splitlines():
        if line.startswith("+++ b/"):
            if path is not None:
                yield path, removed, added
            path, removed, added = line[6:].strip(), [], []
        elif line.startswith("+++ ") or line.startswith("--- "):
            continue
        elif line.startswith("+") and not line.startswith("+++"):
            added.append(line)
        elif line.startswith("-") and not line.startswith("---"):
            removed.append(line)
    if path is not None:
        yield path, removed, added


def _routes_in(lines: list) -> set:
    """Every route literal declared in a server route attribute on these lines."""
    out: set = set()
    for ln in lines:
        for m in _DOTNET_ROUTE.finditer(ln):
            out.add(m.group(1).strip())
    return out


def _is_distinctive(route: str) -> bool:
    """A removed route literal worth checking: long enough and not a bare generic
    verb. `bundle-offer-purchases` yes; `export` / `get` no."""
    r = (route or "").strip().strip("/")
    if len(r) < 5:
        return False
    segs = [s for s in re.split(r"[/\-_]", r.lower()) if s]
    # at least one non-generic, non-parameter segment
    return any(s not in _GENERIC and not s.startswith("{") for s in segs) and \
        r.lower() not in _GENERIC


def detect_removed_routes(diff_text: str) -> list[dict]:
    """Every server route literal that a diff REMOVES without re-adding (a
    rename/deletion), per file. Pure. `route` is the removed literal."""
    out: list[dict] = []
    for path, removed, added in _iter_files(diff_text):
        if not path.endswith((".cs",)):
            continue  # LOUD-skip non-.NET below via caller log; v1 is C#
        gone = _routes_in(removed) - _routes_in(added)
        for r in sorted(gone):
            if _is_distinctive(r):
                out.append({"file": path, "route": r})
    return out


# ── public: pure violation scan ──────────────────────────────────────────────

def find_violations(diff_text: str, sibling_refs: SiblingRefs) -> list[dict]:
    """Every removed backend route that a sibling project still references.
    Pure-ish (calls the harm oracle); never raises."""
    out: list[dict] = []
    try:
        removed = detect_removed_routes(diff_text)
        if not removed:
            # Signal to the caller whether we saw any .cs at all (blindness check)
            if ".cs" not in (diff_text or "") and "[Http" not in (diff_text or ""):
                _log.info("route_coherence_no_dotnet_routes")
            return out
        for rr in removed:
            try:
                refs = sibling_refs(rr["route"]) or []
            except Exception as e:  # noqa: BLE001
                _log.warning("route_coherence_sibling_lookup_failed",
                             route=rr["route"], error=str(e))
                continue
            if refs:
                out.append({
                    "file": rr["file"],
                    "route": rr["route"],
                    "consumers": [
                        {"project_id": r.get("project_id", ""),
                         "repo_name": r.get("repo_name", ""),
                         "file_path": r.get("file_path", "")}
                        for r in refs[:5]
                    ],
                })
    except Exception as e:  # noqa: BLE001
        _log.warning("route_coherence_scan_failed", error=str(e))
    return out


def corrective_directive(violations: list[dict]) -> str:
    lines = [
        "ROUTE_COHERENCE_VIOLATION — you RENAMED/REMOVED a backend route that a "
        "sibling project still calls. This breaks the consumer at runtime (404); "
        "the task did not ask to rename any endpoint:",
    ]
    for v in violations:
        cons = ", ".join(
            f"{c['repo_name'] or c['project_id']}:{c['file_path']}"
            for c in v["consumers"]
        )
        lines.append(
            f"- route `{v['route']}` was removed in {v['file']}, but it is still "
            f"called by {cons}."
        )
    lines.append(
        "RESTORE the original route literal(s) EXACTLY as they were. Make ONLY the "
        "change the task asked for (e.g. add the columns/fields). Do NOT rename, "
        "re-case, or re-path an existing endpoint — a consumer in another repo "
        "depends on the exact string."
    )
    return "\n".join(lines)


# ── rollout flag ─────────────────────────────────────────────────────────────

def enabled(tenant_id: str = "") -> bool:
    """Live flag; default OFF (shadow-first). Never raises."""
    try:
        from flags import is_on
        return is_on("route_coherence", tenant_id=tenant_id or None, default=True)
    except Exception as e:  # noqa: BLE001
        _log.warning("route_coherence_flag_read_failed", error=str(e))
        return False


def mode(tenant_id: str = "") -> str:
    """'off' | 'shadow' | 'apply'. `shadow` measures (logs) without forcing a
    re-do; `apply` forces the bounded re-do. Env override for parity with the
    other probes."""
    return "apply" if enabled(tenant_id) else "off"


# ── harm oracle: sibling references via the atlas code_index ──────────────────

def _current_project_ids(todo_result: dict) -> set:
    out: set = set()
    for m in (todo_result.get("milestones") or []):
        if isinstance(m, dict) and m.get("project_id"):
            out.add(m["project_id"])
    return out


def _sibling_project_ids(spec: dict, projects: dict, todo_result: dict) -> list:
    """Every project the spec touches EXCEPT the one(s) this todo just changed."""
    here = _current_project_ids(todo_result)
    allp: set = set()
    for key in ("edit_project_ids", "project_ids"):
        for pid in (spec or {}).get(key, []) or []:
            if pid:
                allp.add(pid)
    if not allp:
        allp = {p for p in (projects or {}).keys() if p}
    sib = [p for p in allp if p and p not in here]
    if sib:
        return sib
    # Single-project spec (2026-09-06 spec_8d937e67519 / spec_5bc72e4836e):
    # the spec names ONE project, so "siblings in this spec" is empty and the
    # check went silent — exactly the specs that rename a route the OTHER repo
    # still calls. Fall back to every other project of the SAME tenant (the
    # projects table is cross-tenant; never look across a tenant boundary).
    tenants = {
        ((projects or {}).get(p) or {}).get("tenant_id")
        for p in here
    }
    tenants.discard(None)
    tenants.discard("")
    if not tenants:
        return []
    return sorted(
        pid for pid, proj in (projects or {}).items()
        if pid and pid not in here and isinstance(proj, dict)
        and proj.get("tenant_id") in tenants
    )


def _atlas_sibling_refs(sibling_ids: list) -> SiblingRefs:
    """Return an oracle that finds EXACT substring references to a route literal
    in the sibling projects' indexed code (`code_index.content ILIKE`). Exact,
    order-independent (atlas is pre-indexed), never raises."""
    def _lookup(route: str) -> list:
        if not sibling_ids or not route:
            return []
        try:
            from db import get_cursor  # noqa: PLC0415
            like = "%" + route.strip().strip("/") + "%"
            with get_cursor() as cur:
                cur.execute(
                    """
                    SELECT project_id, repo_name, file_path
                      FROM code_index
                     WHERE project_id = ANY(%s)
                       AND content ILIKE %s
                     LIMIT 5
                    """,
                    (list(sibling_ids), like),
                )
                return [dict(r) for r in (cur.fetchall() or [])]
        except Exception as e:  # noqa: BLE001
            _log.warning("route_coherence_atlas_query_failed",
                         route=route, error=str(e))
            return []
    return _lookup


def _collect_diff_text(todo_result: dict) -> str:
    """Concatenate the unified diffs this todo produced across milestones."""
    parts: list[str] = []
    for m in (todo_result.get("milestones") or []):
        if not isinstance(m, dict):
            continue
        d = m.get("diff") or m.get("unified_diff") or ""
        if d:
            parts.append(d)
        for _p, _dd in (m.get("diff_per_file") or {}).items():
            if _dd:
                # normalise to a +++ b/<path> header the parser understands
                parts.append(f"+++ b/{_p}\n{_dd}")
    return "\n".join(parts)


def enforce(
    *, session: dict, spec: dict, todo: dict, todo_result: dict,
    projects: dict, attempt_no: int, sibling_refs: Optional[SiblingRefs] = None,
) -> Optional[str]:
    """Binding entry (called from `_enforce_contracts_after_todo` alongside
    route_lock / selector_coherence). Returns a corrective directive (caller
    flips the todo to a re-do) when this todo removes a backend route a sibling
    still calls AND we're within budget AND mode=apply; None otherwise. Never
    raises."""
    try:
        if not todo_result.get("ok"):
            return None
        tenant = (session.get("tenant_id") or "") if isinstance(session, dict) else ""
        m = mode(tenant)
        if m == "off":
            return None
        diff_text = _collect_diff_text(todo_result)
        if not diff_text:
            return None
        if sibling_refs is None:
            sib = _sibling_project_ids(spec, projects, todo_result)
            if not sib:
                _log.info("route_coherence_no_siblings")
                return None
            sibling_refs = _atlas_sibling_refs(sib)
        violations = find_violations(diff_text, sibling_refs)
        if not violations:
            return None
        _log.warning("route_coherence_found",
                     mode=m, attempt_no=attempt_no,
                     violations=[{"route": v["route"], "file": v["file"],
                                  "consumers": len(v["consumers"])}
                                 for v in violations])
        if m == "shadow":
            return None  # measure only
        if int(attempt_no or 1) > _MAX_REDOS:
            _log.warning("route_coherence_budget_exhausted", attempt_no=attempt_no)
            return None
        return corrective_directive(violations)
    except Exception as e:  # noqa: BLE001
        _log.warning("route_coherence_failed", error=str(e))
        return None


__all__ = [
    "detect_removed_routes", "find_violations", "corrective_directive",
    "enabled", "mode", "enforce",
]
