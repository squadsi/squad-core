"""
api/versioning.py — API versioning via path prefix.

Strategy:
- /api/v1/* is the canonical versioned path
- /api/* routes still work (backward compat) but add a deprecation header
- When v2 comes, both v1 and v2 coexist

Usage in main.py:
    from api.versioning import mount_versioned_api
    mount_versioned_api(app)
"""

from fastapi import FastAPI, Request, Response
from fastapi.routing import APIRoute
from starlette.middleware.base import BaseHTTPMiddleware

# Current API version
CURRENT_VERSION = "v1"


class DeprecationMiddleware(BaseHTTPMiddleware):
    """
    Adds deprecation header to unversioned /api/* requests.
    Tells clients to migrate to /api/v1/*.
    """

    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        path = request.url.path

        # Only add header to unversioned /api/ routes (not /api/v1/)
        if path.startswith("/api/") and not path.startswith("/api/v1/") and not path.startswith("/api/v2/"):
            response.headers["X-API-Deprecation"] = "This endpoint path is deprecated. Use /api/v1/ prefix."
            response.headers["X-API-Version"] = CURRENT_VERSION

        # Always add version header to versioned routes
        if path.startswith(f"/api/{CURRENT_VERSION}/"):
            response.headers["X-API-Version"] = CURRENT_VERSION

        return response


def mount_versioned_api(app: FastAPI):
    """
    Mount versioned routes. After all routers are included, this creates
    /api/v1/* aliases for every /api/* route.

    Call this AFTER all include_router() calls.
    """
    app.add_middleware(DeprecationMiddleware)

    # Collect all existing /api/* routes
    existing_routes = []
    for route in app.routes:
        if isinstance(route, APIRoute) and route.path.startswith("/api/"):
            existing_routes.append(route)

    # Create /api/v1/* aliases
    # Track by (path, methods) to avoid skipping different methods on the same path.
    # e.g. GET /api/users and POST /api/users are separate routes that both need v1 aliases.
    existing_v1 = {
        (r.path, frozenset(r.methods or set()))
        for r in app.routes if isinstance(r, APIRoute) and r.path.startswith("/api/")
    }

    for route in existing_routes:
        v1_path = route.path.replace("/api/", f"/api/{CURRENT_VERSION}/", 1)
        route_methods = frozenset(route.methods) if route.methods else frozenset({"GET"})

        if (v1_path, route_methods) in existing_v1:
            continue

        app.add_api_route(
            v1_path,
            route.endpoint,
            methods=list(route_methods),
            dependencies=route.dependencies,
            tags=route.tags or [],
            include_in_schema=True,
            name=f"v1_{route.name}" if route.name else None,
        )
        existing_v1.add((v1_path, route_methods))

    # Count what was created
    v1_count = sum(1 for r in app.routes if isinstance(r, APIRoute) and r.path.startswith(f"/api/{CURRENT_VERSION}/"))
    print(f"[versioning] Mounted {v1_count} routes under /api/{CURRENT_VERSION}/")
