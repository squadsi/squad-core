"""RESTful resource-macro expansion shared by the Ruby (Rails) and PHP
(Laravel) adapters.

`resources :offers` / `Route::apiResource('posts', …)` register up to seven
routes in ONE line; the extractors used to see none of them, so a producer
whose whole feature was a resource macro yielded zero facts and every
contract on it was "never built" (2026-09-06 extractor audit, PR 461).

The tables are the frameworks' documented defaults. Param names are the
framework's own (`:id` for Rails, the singular resource for Laravel) — the
agreement rule is param-name agnostic, so either compares equal to `{id}`.
"""

from __future__ import annotations

# action → (method, suffix); `{id}` / `{param}` placeholders filled per call.
_RAILS_PLURAL: tuple[tuple[str, str, str], ...] = (
    ("index", "GET", ""),
    ("new", "GET", "/new"),
    ("create", "POST", ""),
    ("show", "GET", "/{id}"),
    ("edit", "GET", "/{id}/edit"),
    ("update", "PUT", "/{id}"),
    ("update", "PATCH", "/{id}"),
    ("destroy", "DELETE", "/{id}"),
)
_RAILS_SINGULAR: tuple[tuple[str, str, str], ...] = (
    ("new", "GET", "/new"),
    ("create", "POST", ""),
    ("show", "GET", ""),
    ("edit", "GET", "/edit"),
    ("update", "PUT", ""),
    ("update", "PATCH", ""),
    ("destroy", "DELETE", ""),
)
_LARAVEL_RESOURCE: tuple[tuple[str, str, str], ...] = (
    ("index", "GET", ""),
    ("create", "GET", "/create"),
    ("store", "POST", ""),
    ("show", "GET", "/{id}"),
    ("edit", "GET", "/{id}/edit"),
    ("update", "PUT", "/{id}"),
    ("update", "PATCH", "/{id}"),
    ("destroy", "DELETE", "/{id}"),
)
_LARAVEL_API_ONLY = frozenset({"index", "store", "show", "update", "destroy"})


def _select(table, only: set[str] | None, except_: set[str] | None):
    for action, method, suffix in table:
        if only is not None and action not in only:
            continue
        if except_ and action in except_:
            continue
        yield action, method, suffix


def rails_resource_routes(
    prefix: str, name: str, *, singular: bool = False,
    only: set[str] | None = None, except_: set[str] | None = None,
    param: str = ":id",
) -> list[tuple[str, str, str]]:
    """[(action, METHOD, path)] for `resources :name` (or `resource :name`
    when `singular`) under `prefix` — Rails' seven defaults, filtered by
    `only:` / `except:`."""
    base = f"{prefix.rstrip('/')}/{name.strip('/')}"
    table = _RAILS_SINGULAR if singular else _RAILS_PLURAL
    return [(a, m, base + s.replace("{id}", param))
            for a, m, s in _select(table, only, except_)]


def laravel_resource_routes(
    prefix: str, name: str, *, api: bool = False,
    only: set[str] | None = None, except_: set[str] | None = None,
) -> list[tuple[str, str, str]]:
    """[(action, METHOD, path)] for `Route::resource('name', …)` (seven
    routes) or `Route::apiResource` (`api=True`: no create/edit) under
    `prefix`. The route parameter is Laravel's singular of the LAST segment
    (`posts` → `{post}`, `photos.comments` → `{comment}`)."""
    seg = name.strip("/").split(".")[-1] or "id"
    param = "{" + (seg[:-1] if seg.endswith("s") and len(seg) > 1 else seg) + "}"
    base = f"{prefix.rstrip('/')}/{name.strip('/').replace('.', '/')}"
    if only is None and api:
        only = set(_LARAVEL_API_ONLY)
    elif only is not None and api:
        only = only & _LARAVEL_API_ONLY
    return [(a, m, base + s.replace("{id}", param))
            for a, m, s in _select(_LARAVEL_RESOURCE, only, except_)]


__all__ = ["laravel_resource_routes", "rails_resource_routes"]
