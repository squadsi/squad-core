"""atlas/tenant_reads.py — TENANT-WIDE atlas reads for Projects (R4.1, R9.3).

The Projects inventory sweeps EVERY repo of a tenant (across workspaces), so
it cannot lean on the workspace filter the per-spec atlas reads use. Every
query here is anchored on an explicit `tenant_id = %s` predicate (first, so
the (tenant_id, …) indexes of migration 036 serve it) because the prod app
role is NOT subject to the atlas RLS policy (row_security_active() is false
for it — see PROJECTS Phase 0 report). Blank tenant ids are rejected.

Read-only. Callers: Projects inventory (Phase 2a, initiatives/inventory.py) —
.
"""
from __future__ import annotations

from typing import Any, Iterable, Optional

from .db import _NODE_COLS, _bounded, _row_to_node, tenant_cursor

_MAX_TERMS = 40
_MAX_LIMIT = 20_000


def _require_tenant(tenant_id: str) -> str:
    t = (tenant_id or "").strip()
    if not t:
        raise ValueError("atlas.tenant_reads: tenant_id is required")
    return t


def tenant_index_status(tenant_id: str) -> list[dict[str, Any]]:
    """One row per indexed repo of the tenant: workspace_id, project_id,
    repo_name, nodes, last_indexed — the "repos scanned + index date" header
    of an inventory report (R4.1)."""
    t = _require_tenant(tenant_id)
    with tenant_cursor(t) as cur:
        cur.execute(
            """
            SELECT workspace_id, project_id, repo_name,
                   COUNT(*) AS nodes, MAX(indexed_at) AS last_indexed
            FROM project_atlas
            WHERE tenant_id = %s
            GROUP BY workspace_id, project_id, repo_name
            ORDER BY workspace_id, project_id, repo_name
            """,
            (t,),
        )
        return [dict(r) for r in (cur.fetchall() or [])]


def tenant_candidates(
    tenant_id: str,
    *,
    terms: Iterable[str],
    kinds: Optional[Iterable[str]] = None,
    project_ids: Optional[Iterable[str]] = None,
    limit: int = 5000,
) -> list:
    """Atlas nodes of ONE tenant whose name / file_path / body_snippet match
    any of `terms` (case-insensitive substring). Optionally restricted to
    kinds and to a set of the tenant's projects (repos). Deterministic order;
    a read that hits `limit` comes back as a TruncatedList."""
    t = _require_tenant(tenant_id)
    pats = [f"%{s.strip()}%" for s in (terms or []) if s and s.strip()][:_MAX_TERMS]
    if not pats:
        return []
    clauses = ["tenant_id = %s",
               "(name ILIKE ANY(%s) OR file_path ILIKE ANY(%s) "
               "OR body_snippet ILIKE ANY(%s))"]
    args: list[Any] = [t, pats, pats, pats]
    k = [x for x in (kinds or []) if x]
    if k:
        clauses.append("kind = ANY(%s)")
        args.append(k)
    pids = [p for p in (project_ids or []) if p]
    if pids:
        clauses.append("project_id = ANY(%s)")
        args.append(pids)
    bound = max(1, min(_MAX_LIMIT, int(limit or 1)))
    args.append(bound + 1)
    with tenant_cursor(t) as cur:
        cur.execute(
            f"""
            SELECT {_NODE_COLS}
            FROM project_atlas
            WHERE {' AND '.join(clauses)}
            ORDER BY project_id, file_path, line_start NULLS LAST, id
            LIMIT %s
            """,
            tuple(args),
        )
        rows = cur.fetchall() or []
    return _bounded([_row_to_node(r) for r in rows], bound)


# ── Phase 2a inventory sweep ──────────────────────────────────────────────

_SWEEP_MAX_TERMS = 64
_CODE_KINDS = ("file", "function", "class", "endpoint", "db_table", "db_query", "route",
               "caller", "env_var", "config")
# 'calls' edges are name-based and very noisy for C# (millions of rows): they
# are counted separately and never alone make an item reachable.
LINK_TYPES_STRONG = ("imports", "frontend_calls_endpoint", "endpoint_reads_table",
                     "endpoint_writes_table", "extends", "shares_table")


def like_escape(s: str) -> str:
    """Literal substring → ILIKE-safe (\\ % _ escaped; default escape char)."""
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def tenant_sweep(
    tenant_id: str,
    *,
    terms: Iterable[str],
    project_ids: Optional[Iterable[str]] = None,
    kinds: Iterable[str] = _CODE_KINDS,
    limit: int = 20_000,
) -> list:
    """Capability sweep over ONE tenant's atlas: nodes whose name, file_path,
    signature or body_snippet — or, for file nodes, attrs (http calls,
    imports) — contain any literal term (case-insensitive). Terms are
    literals: LIKE wildcards are escaped. Deterministic order; hitting the
    bound returns a TruncatedList."""
    t = _require_tenant(tenant_id)
    pats = [f"%{like_escape(s.strip())}%" for s in (terms or []) if s and s.strip()]
    pats = pats[:_SWEEP_MAX_TERMS]
    if not pats:
        return []
    clauses = ["tenant_id = %s", "kind = ANY(%s)",
               "(name ILIKE ANY(%s) OR file_path ILIKE ANY(%s) "
               "OR signature ILIKE ANY(%s) OR body_snippet ILIKE ANY(%s) "
               "OR (kind = 'file' AND attrs_json::text ILIKE ANY(%s)))"]
    args: list[Any] = [t, list(kinds), pats, pats, pats, pats, pats]
    pids = [p for p in (project_ids or []) if p]
    if pids:
        clauses.append("project_id = ANY(%s)")
        args.append(pids)
    bound = max(1, min(_MAX_LIMIT * 3, int(limit or 1)))
    args.append(bound + 1)
    with tenant_cursor(t) as cur:
        cur.execute(
            f"""
            SELECT {_NODE_COLS}
            FROM project_atlas
            WHERE {' AND '.join(clauses)}
            ORDER BY project_id, file_path, line_start NULLS LAST, id
            LIMIT %s
            """,
            tuple(args),
        )
        rows = cur.fetchall() or []
    return _bounded([_row_to_node(r) for r in rows], bound)


def tenant_file_symbols(tenant_id: str, *, keys: Iterable[tuple],
                        limit: int = 80_000) -> list[dict]:
    """Every node (id, kind, name, line, attrs path/method, file attrs) in the
    given (project_id, file_path) files of ONE tenant — entry points, link
    targets and the file-size check of the endpoint-level second pass."""
    t = _require_tenant(tenant_id)
    ks = [(str(p), str(f)) for p, f in (keys or []) if p and f][:_MAX_LIMIT]
    if not ks:
        return []
    out: list[dict] = []
    bound = max(1, int(limit or 1))
    for i in range(0, len(ks), 500):
        chunk = ks[i:i + 500]
        with tenant_cursor(t) as cur:
            cur.execute(
                """
                SELECT id, project_id, repo_name, kind, name, file_path, line_start,
                       attrs_json->>'method' AS method, attrs_json->>'path' AS path,
                       CASE WHEN kind = 'file' THEN attrs_json->'http_calls' END AS http_calls,
                       CASE WHEN kind = 'file' THEN attrs_json->>'lines' END AS lines
                FROM project_atlas
                WHERE tenant_id = %s
                  AND (project_id, file_path) IN (
                      SELECT * FROM unnest(%s::text[], %s::text[]))
                ORDER BY project_id, file_path, line_start NULLS LAST, id
                LIMIT %s
                """,
                (t, [p for p, _ in chunk], [f for _, f in chunk], bound + 1),
            )
            out.extend(dict(r) for r in (cur.fetchall() or []))
        if len(out) > bound:
            from .db import TruncatedList  # noqa: PLC0415
            return TruncatedList(out[:bound])
    return out


def tenant_link_counts(
    tenant_id: str,
    ids: Iterable[int],
    *,
    direction: str = "in",
    link_types: Iterable[str] = LINK_TYPES_STRONG,
) -> dict:
    """{atlas_id: {link_type: n_distinct_other_files}} — links from (in) / to
    (out) OTHER files of the same tenant. Batched; one tenant only."""
    t = _require_tenant(tenant_id)
    id_list = sorted({int(i) for i in (ids or []) if i is not None})
    if not id_list:
        return {}
    me, other = ("dst_atlas_id", "src_atlas_id") if direction == "in" else (
        "src_atlas_id", "dst_atlas_id")
    out: dict = {}
    for i in range(0, len(id_list), 400):
        chunk = id_list[i:i + 400]
        with tenant_cursor(t) as cur:
            cur.execute(
                f"""
                SELECT l.{me} AS atlas_id, l.link_type,
                       COUNT(DISTINCT (o.project_id, o.file_path)) AS n
                FROM project_atlas_links l
                JOIN project_atlas o ON o.id = l.{other} AND o.tenant_id = l.tenant_id
                JOIN project_atlas m ON m.id = l.{me} AND m.tenant_id = l.tenant_id
                WHERE l.tenant_id = %s AND l.{me} = ANY(%s) AND l.link_type = ANY(%s)
                  AND (o.file_path <> m.file_path OR o.project_id <> m.project_id)
                GROUP BY 1, 2
                """,
                (t, chunk, list(link_types)),
            )
            for r in cur.fetchall() or []:
                out.setdefault(int(r["atlas_id"]), {})[r["link_type"]] = int(r["n"])
    return out


_PREFIXED_COLS = ", ".join(f"s.{c.strip()}" for c in _NODE_COLS.split(","))


def tenant_endpoints_for_tables(tenant_id: str, table_ids: Iterable[int],
                                limit: int = 5000) -> list[tuple]:
    """(table_atlas_id, link_type, endpoint AtlasNode) for endpoints that
    read/write the given db_table nodes (endpoint→table links, R4.2)."""
    t = _require_tenant(tenant_id)
    ids = sorted({int(i) for i in (table_ids or []) if i is not None})[:_MAX_LIMIT]
    if not ids:
        return []
    bound = max(1, min(_MAX_LIMIT, int(limit or 1)))
    with tenant_cursor(t) as cur:
        cur.execute(
            f"""
            SELECT l.dst_atlas_id AS table_id, l.link_type AS link_type, {_PREFIXED_COLS}
            FROM project_atlas_links l
            JOIN project_atlas s ON s.id = l.src_atlas_id AND s.tenant_id = l.tenant_id
            WHERE l.tenant_id = %s AND l.dst_atlas_id = ANY(%s)
              AND l.link_type IN ('endpoint_reads_table', 'endpoint_writes_table')
            ORDER BY s.project_id, s.file_path, s.line_start NULLS LAST
            LIMIT %s
            """,
            (t, ids, bound + 1),
        )
        rows = cur.fetchall() or []
    rows = rows[:bound]
    return [(int(r["table_id"]), r["link_type"], _row_to_node(r)) for r in rows]


def tenant_endpoint_index(tenant_id: str, limit: int = 20_000) -> list[dict]:
    """Every endpoint of the tenant: {id, project_id, repo_name, file_path,
    line_start, method, path} — for http-call → endpoint reachability."""
    t = _require_tenant(tenant_id)
    bound = max(1, min(_MAX_LIMIT, int(limit or 1)))
    with tenant_cursor(t) as cur:
        cur.execute(
            """
            SELECT id, project_id, repo_name, file_path, line_start, name,
                   attrs_json->>'method' AS method, attrs_json->>'path' AS path
            FROM project_atlas
            WHERE tenant_id = %s AND kind = 'endpoint'
            ORDER BY project_id, file_path, line_start NULLS LAST
            LIMIT %s
            """,
            (t, bound),
        )
        return [dict(r) for r in (cur.fetchall() or [])]


def tenant_name_references(tenant_id: str, names: Iterable[str], *,
                           project_ids: Optional[Iterable[str]] = None,
                           chunk: int = 60, limit: int = 50_000) -> dict:
    """{name: {(project_id, file_path), ...}} — nodes of ONE tenant that mention
    the identifier / module stem as a whole word: function, class and endpoint
    bodies + signatures (a controller doing new FooCommand(...), a route whose
    handler is FooView) and file import lists (attrs). Reachability evidence
    where the index has no usage edge (C# MediatR commands, Django views,
    Angular components imported by path)."""
    import re as _re  # noqa: PLC0415
    t = _require_tenant(tenant_id)
    ns = sorted({n for n in (names or [])
                 if n and _re.fullmatch(r"[A-Za-z_][A-Za-z0-9_./\-]{3,80}", n)})
    out: dict = {}
    pids = [p for p in (project_ids or []) if p]
    for i in range(0, len(ns), max(1, chunk)):
        part = ns[i:i + chunk]
        rx = r"\m(" + "|".join(_re.escape(n) for n in part) + r")\M"
        clauses = ["a.tenant_id = %s",
                   "((a.kind IN ('function', 'class', 'endpoint') "
                   "AND (a.body_snippet ~ %s OR a.signature ~ %s)) "
                   "OR (a.kind = 'file' AND a.attrs_json->>'imports' ~ %s))"]
        args: list[Any] = [t, rx, rx, rx]
        if pids:
            clauses.append("a.project_id = ANY(%s)")
            args.append(pids)
        args.append(int(limit))
        with tenant_cursor(t) as cur:
            cur.execute(
                f"""
                SELECT DISTINCT a.project_id, a.file_path, a.name AS node_name,
                       (regexp_matches(COALESCE(a.body_snippet, '') || ' '
                                       || COALESCE(a.signature, '') || ' '
                                       || COALESCE(a.attrs_json->>'imports', ''),
                                       %s, 'g'))[1] AS ref
                FROM project_atlas a
                WHERE {' AND '.join(clauses)}
                LIMIT %s
                """,
                (rx, *args),
            )
            for r in cur.fetchall() or []:
                if r["ref"] and r["ref"] != r.get("node_name"):
                    out.setdefault(r["ref"], set()).add((r["project_id"], r["file_path"]))
    return out


def tenant_route_index(tenant_id: str, limit: int = 20_000) -> list[dict]:
    """Every front-end route of the tenant: {project_id, repo_name, file_path,
    path} — maps lazy-loaded pages (no import edge) to a live route."""
    t = _require_tenant(tenant_id)
    bound = max(1, min(_MAX_LIMIT, int(limit or 1)))
    with tenant_cursor(t) as cur:
        cur.execute(
            """
            SELECT project_id, repo_name, file_path,
                   COALESCE(attrs_json->>'path', name) AS path
            FROM project_atlas
            WHERE tenant_id = %s AND kind = 'route'
            LIMIT %s
            """,
            (t, bound),
        )
        return [dict(r) for r in (cur.fetchall() or [])]
