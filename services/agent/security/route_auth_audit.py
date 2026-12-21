"""Route-auth audit: every route of the app must make an explicit auth decision.

Walks app.routes (APIRoute, websocket routes, mounts - recursing into mounted
routers) and classifies each route either by an auth callable in its FastAPI
dependant tree (security.route_auth_registry.AUTH_DEPENDENCIES) or by an
explicit, reviewed entry in security.route_auth_registry. See that module for
the categories and rules.

Pure functions here; tests/test_route_auth_registry.py drives them. Running
the module builds the real main.app and writes a JSON report:

    python -m security.route_auth_audit --out /tmp/route_auth.json

(needs the usual import-time env: a dummy, unreachable DATABASE_URL plus
ADMIN_WEB_TOKEN, INTERNAL_WA_SECRET and CORS_ORIGINS - see the test).
"""
from __future__ import annotations

import argparse
import ast
import inspect
import json
import logging
import re
import textwrap
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Iterable

from security import route_auth_registry as reg

_log = logging.getLogger(__name__)

V1_PREFIX = "/api/v1/"
_PARAM_RE = re.compile(r"\{[^}]*\}")


@dataclass
class RouteInfo:
    methods: str                 # "GET", "GET,PUT", "WS", "MOUNT"
    path: str                    # as registered
    canonical: str               # /api/v1/x -> /api/x
    handler: str                 # module.qualname of the endpoint
    endpoint: Any = None
    deps: list[str] = field(default_factory=list)
    index: int = 0               # registration order

    @property
    def label(self) -> str:
        return f"{self.methods} {self.path} ({self.handler})"


def qualname(obj: Any) -> str:
    mod = getattr(obj, "__module__", None) or "?"
    name = getattr(obj, "__qualname__", None) or getattr(obj, "__name__", None) or type(obj).__name__
    return f"{mod}.{name}"


def canonical_path(path: str) -> str:
    if path.startswith(V1_PREFIX):
        return "/api/" + path[len(V1_PREFIX):]
    return path


def dependency_names(dependant: Any) -> list[str]:
    """module.qualname of every callable in the dependant tree (recursive)."""
    out: list[str] = []
    stack = list(getattr(dependant, "dependencies", []) or [])
    while stack:
        dep = stack.pop()
        if getattr(dep, "call", None) is not None:
            out.append(qualname(dep.call))
        stack.extend(getattr(dep, "dependencies", []) or [])
    return out


def _methods_key(route: Any) -> str:
    from fastapi.routing import APIWebSocketRoute
    from starlette.routing import WebSocketRoute
    if isinstance(route, (APIWebSocketRoute, WebSocketRoute)):
        return "WS"
    methods = sorted(m for m in (getattr(route, "methods", None) or ()) if m != "HEAD")
    return ",".join(methods) or "HEAD"


def collect_routes(routes: Iterable[Any], prefix: str = "", _start: int = 0) -> list[RouteInfo]:
    """Flatten app.routes into RouteInfo, recursing into mounted routers."""
    from starlette.routing import Mount
    out: list[RouteInfo] = []
    for route in routes:
        path = prefix + (getattr(route, "path", "") or "")
        if isinstance(route, Mount):
            sub = getattr(route, "routes", None) or []
            if sub:
                out.extend(collect_routes(sub, path, _start + len(out)))
            else:
                out.append(RouteInfo("MOUNT", path, canonical_path(path), f"mount:{route.name}",
                                     index=_start + len(out)))
            continue
        endpoint = getattr(route, "endpoint", None)
        dependant = getattr(route, "dependant", None)
        out.append(RouteInfo(
            methods=_methods_key(route),
            path=path,
            canonical=canonical_path(path),
            handler=qualname(endpoint) if endpoint is not None else type(route).__name__,
            endpoint=endpoint,
            deps=dependency_names(dependant) if dependant is not None else [],
            index=_start + len(out),
        ))
    return out


def _dotted(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    return ""


def handler_uses_verifier(endpoint: Any, verifier: str) -> bool:
    """True when the handler body really calls verifier (last dotted segment
    match, so aliased imports like _wa_hmac.compare_digest count), or - for
    "env:NAME" - references the env secret NAME as a string literal."""
    if endpoint is None or not verifier:
        return False
    try:
        src = textwrap.dedent(inspect.getsource(inspect.unwrap(endpoint)))
        tree = ast.parse(src)
    except (OSError, TypeError, SyntaxError) as exc:
        _log.warning("route_auth_audit: no source for %s: %s", qualname(endpoint), exc)
        return False
    if verifier.startswith("env:"):
        name = verifier[4:]
        return any(isinstance(n, ast.Constant) and n.value == name for n in ast.walk(tree))
    want = verifier.rsplit(".", 1)[-1]
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            dotted = _dotted(node.func)
            if dotted and dotted.rsplit(".", 1)[-1] == want:
                return True
    return False


def audit(
    routes: list[RouteInfo],
    registry: list[reg.RouteAuth] | None = None,
    known_gaps: list[reg.RouteAuth] | None = None,
    auth_dependencies: dict[str, str] | None = None,
    tenant_scoped_admin: dict[tuple[str, str], str] | None = None,
    super_verifiers: frozenset[str] | None = None,
    admin_prefixes: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    registry = reg.ROUTE_REGISTRY if registry is None else registry
    known_gaps = reg.KNOWN_GAPS if known_gaps is None else known_gaps
    auth_dependencies = reg.AUTH_DEPENDENCIES if auth_dependencies is None else auth_dependencies
    tenant_scoped_admin = reg.TENANT_SCOPED_ADMIN if tenant_scoped_admin is None else tenant_scoped_admin
    super_verifiers = reg.SUPER_ADMIN_VERIFIERS if super_verifiers is None else super_verifiers
    admin_prefixes = reg.ADMIN_PREFIXES if admin_prefixes is None else admin_prefixes

    violations: list[str] = []
    gaps: list[str] = []
    counts: Counter[str] = Counter()

    entries: dict[tuple[str, str, str], reg.RouteAuth] = {}
    for e in list(registry) + list(known_gaps):
        key = (e.methods, e.path, e.handler)
        if key in entries:
            violations.append(f"duplicate registry entry: {e.methods} {e.path} ({e.handler})")
        entries[key] = e
        if e.category not in reg.CATEGORIES:
            violations.append(f"unknown category {e.category!r}: {e.methods} {e.path}")
        if not (e.reason or "").strip():
            violations.append(f"registry entry without a reason: {e.methods} {e.path}")
        if e.category in ("webhook-signed", "in-handler-auth") and not e.verifier:
            violations.append(f"{e.category} entry must name its verifier: {e.methods} {e.path}")
        if e.category == "known-gap" and not e.fix:
            violations.append(f"known-gap entry must carry a recommended fix: {e.methods} {e.path}")
    gap_keys = {(e.methods, e.path, e.handler) for e in known_gaps}
    for key in gap_keys:
        if entries[key].category != "known-gap":
            violations.append(f"KNOWN_GAPS entry must use category 'known-gap': {key[0]} {key[1]}")

    used: set[tuple[str, str, str]] = set()
    for r in routes:
        key = (r.methods, r.canonical, r.handler)
        entry = entries.get(key)
        levels = {auth_dependencies[d] for d in r.deps if d in auth_dependencies}
        is_admin = r.canonical.startswith(admin_prefixes)
        tenant_ok = all((m, r.canonical) in tenant_scoped_admin for m in r.methods.split(","))
        if entry is not None:
            used.add(key)

        if levels:
            counts["dependency:" + ("super" if "super" in levels else sorted(levels)[0])] += 1
            if entry is not None:
                violations.append(f"{r.label} now has an auth dependency; remove its registry entry "
                                  f"(registered as {entry.category})")
            if is_admin and "super" not in levels and not tenant_ok:
                violations.append(f"{r.label} is an admin/ops route on {sorted(levels)} - needs "
                                  "verify_super_admin (or a TENANT_SCOPED_ADMIN entry)")
            continue

        if entry is None:
            violations.append(f"{r.label} has no auth dependency and is not in "
                              "security/route_auth_registry.py")
            counts["unclassified"] += 1
            continue

        counts[entry.category] += 1
        if entry.category in ("webhook-signed", "in-handler-auth") and not handler_uses_verifier(
                r.endpoint, entry.verifier):
            violations.append(f"{r.label} is registered as {entry.category} via {entry.verifier!r}, "
                              "but the handler never calls/references it")
        if is_admin:
            if entry.category in ("public", "known-gap"):
                violations.append(f"{r.label} is an admin/ops route registered as {entry.category}")
            elif (entry.category == "in-handler-auth" and entry.verifier not in super_verifiers
                  and not tenant_ok):
                violations.append(f"{r.label} is an admin/ops route with in-handler {entry.verifier!r} - "
                                  "needs verify_super_admin (or a TENANT_SCOPED_ADMIN entry)")
        if entry.category == "known-gap":
            gaps.append(f"{r.label} [{entry.location}] {entry.reason} -> FIX: {entry.fix}")

    for key, e in entries.items():
        if key not in used:
            violations.append(f"stale registry entry (no such route): {e.methods} {e.path} ({e.handler})")
    for (m, p) in tenant_scoped_admin:
        if not any(p == r.canonical and m in r.methods.split(",") for r in routes):
            violations.append(f"stale TENANT_SCOPED_ADMIN entry (no such route): {m} {p}")

    # Shadowing: the FIRST registered route for a method+path wins in Starlette.
    # An unauthenticated route registered before an authenticated twin silently
    # disables the auth (the 2026 /api/missions duplicate in main.py).
    first: dict[tuple[str, str], RouteInfo] = {}
    for r in sorted(routes, key=lambda x: x.index):
        for m in r.methods.split(","):
            k = (m, _PARAM_RE.sub("{}", r.path))
            if k not in first:
                first[k] = r
                continue
            winner = first[k]
            winner_authed = any(d in auth_dependencies for d in winner.deps)
            if not winner_authed and any(d in auth_dependencies for d in r.deps):
                violations.append(f"{winner.label} has no auth dependency and shadows the authenticated "
                                  f"{r.label} registered after it")

    return {
        "total": len(routes),
        "by_category": dict(sorted(counts.items())),
        "violations": sorted(set(violations)),
        "known_gaps": gaps,
    }


def audit_app(app: Any) -> dict[str, Any]:
    return audit(collect_routes(app.routes))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", required=True, help="write the JSON report here")
    args = ap.parse_args(argv)
    import main as app_module  # noqa: PLC0415 - the real app, built on import
    report = audit_app(app_module.app)
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=1)
    return 1 if report["violations"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
