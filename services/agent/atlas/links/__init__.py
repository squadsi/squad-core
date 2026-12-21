"""atlas.links - endpoint -> table linkage (the CONSUMER side of the data model).

Why (2026-10-24): endpoint_reads/writes_table links only ever originated from
db_query nodes (raw SQL literals), never from endpoint nodes, so the atlas could
not answer "which tables does GET /api/orders touch?". This package follows each
resolved route's handler through the repo's call graph (bounded depth) down to
data access and classifies every reached table as read or write, with file:line
evidence and an empirical confidence.

Contract:
    resolve_links(files: Mapping[rel_path, text], routes: list[Route]) -> list[EndpointLinks]
aligned with routes. Pure + stdlib-only (the Python stack reuses the route
resolver's module index). Never raises on bad source: an unanalysable handler is
reported as status='unresolved' with a reason, never guessed.

Stacks:
  csharp      controllers / minimal APIs -> DI services -> EF Core / Dapper / raw SQL
  python      Django views / DRF viewsets / serializers / forms, FastAPI + Flask -> ORM / SQLAlchemy / raw SQL
  typescript  Express / Next.js / NestJS -> Prisma / TypeORM / Sequelize / knex / raw SQL
"""
from __future__ import annotations

import logging
from typing import Mapping

from ._common import READ, WRITE, Access, EndpointLinks, norm_table, sql_tables

_log = logging.getLogger("atlas.links")


def links_enabled() -> bool:
    """atlas-endpoint-links (default on)."""
    return True


def resolve_links(files: Mapping[str, str], routes: list) -> list[EndpointLinks]:
    from ..routes import is_excluded  # noqa: PLC0415

    src = {r.replace("\\", "/"): t for r, t in files.items()
           if isinstance(t, str) and len(t) <= 5_000_000 and not is_excluded(r.replace("\\", "/"))}
    out: dict[int, EndpointLinks] = {}
    stacks = {r.stack for r in routes}
    if "csharp" in stacks:
        try:
            from . import csharp  # noqa: PLC0415
            csharp.resolve(src, routes, out)
        except (RecursionError, ValueError, MemoryError) as e:
            _log.warning("atlas.links csharp failed: %s", e)
    if "python" in stacks:
        try:
            from . import python  # noqa: PLC0415
            python.resolve(src, routes, out)
        except (RecursionError, ValueError, MemoryError) as e:
            _log.warning("atlas.links python failed: %s", e)
    if "typescript" in stacks:
        try:
            from . import typescript  # noqa: PLC0415
            typescript.resolve(src, routes, out)
        except (RecursionError, ValueError, MemoryError) as e:
            _log.warning("atlas.links typescript failed: %s", e)
    res = []
    for i in range(len(routes)):
        el = out.get(i)
        if el is None:
            el = EndpointLinks(reason="stack not analysed").finish()
        res.append(el)
    return res


__all__ = ["READ", "WRITE", "Access", "EndpointLinks", "links_enabled", "norm_table", "resolve_links", "sql_tables"]
