"""atlas.tools — LangChain @tool functions exposing atlas to LLMs.

Phase 4. Wraps atlas.lookup / atlas.endpoint / atlas.table /
atlas.links_for in the same `@tool`-decorated shape used by
agent.tools.local_tools.build_local_tools — so they plug into the
existing agent tool pool with no orchestrator changes.

Tenancy:
  build_atlas_tools(tenant_id, workspace_id) closes over both. Every
  tool call goes through atlas.* helpers which set the
  squadcode.tenant_id session variable; RLS then enforces the
  isolation we tested in Phase 1.

  Tools refuse to register if tenant_id or workspace_id is empty —
  the build factory returns [] in that case so the agent doesn't get
  half-bound atlas tools that would silently misroute queries.

Caching:
  Each tool result is cached in Redis with a 60-second TTL keyed by
  (tenant_id, tool_name, args_hash). Atlas data only changes on
  reindex (~weekly per workspace), so a 60s cache hit rate of >50%
  is realistic on tight tool-call loops without staleness risk.

  Cache misses on Redis fall through cleanly — the live atlas read
  is the source of truth. Redis being down NEVER breaks tools, only
  removes the speedup.

Output shape:
  Tools return JSON-serializable strings (not raw dicts) so they
  match the LLM-friendly contract every other agent tool follows.
  Result rows are trimmed to the 12 most relevant fields per row +
  capped at sane LIMIT counts (50 nodes / 30 links) to keep prompt
  tokens manageable.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from typing import Any, Optional

from langchain_core.tools import tool

from . import endpoint as atlas_endpoint_lookup
from . import links_for as atlas_links_for
from . import lookup as atlas_lookup_fn
from . import table as atlas_table_lookup
from .db import links_for_many, nodes_by_ids

_tlog = logging.getLogger("atlas.tools")

# ─────────────────────────────────────────────────────────────────────
# Redis cache (best-effort; tool calls are correct regardless of
# whether Redis is up). Same client pattern as flags/service.py.
# ─────────────────────────────────────────────────────────────────────

_redis = None
_redis_unavailable = False
_CACHE_TTL = 60


def _get_redis():
    global _redis, _redis_unavailable
    if _redis_unavailable:
        return None
    if _redis is not None:
        return _redis
    try:
        import redis  # type: ignore
        url = os.getenv("REDIS_URL", "redis://redis:6379/0")
        _redis = redis.from_url(
            url,
            decode_responses=True,
            socket_timeout=1,
            socket_connect_timeout=1,
        )
        _redis.ping()
        return _redis
    except Exception as e:  # noqa: BLE001
        _redis_unavailable = True
        print(f"[atlas.tools] Redis unavailable: {e}", flush=True)
        return None


def _cache_key(tenant_id: str, tool_name: str, args: dict[str, Any], workspace_id: str = "") -> str:
    """Stable digest over args so identical calls hit the same key. The tools
    close over (tenant, workspace): both are in the key, or a project_id=None
    lookup in workspace W1 was served in W2 (cache audit 2026-10-27)."""
    args_norm = json.dumps(args, sort_keys=True, default=str)
    h = hashlib.sha1(args_norm.encode()).hexdigest()[:16]
    # every atlas tool call passes here exactly once → the Ops brain read counter
    from observability import brain_metrics as _bm  # noqa: PLC0415
    _bm.hit("atlas", "read", tenant_id=tenant_id, stage="tool", detail={"tool": tool_name})
    return f"atlas:tools:{tenant_id}:{workspace_id}:{tool_name}:{h}"


def _cache_get(key: str) -> Optional[str]:
    r = _get_redis()
    if r is None:
        return None
    try:
        return r.get(key)
    except Exception:
        return None


def _cache_set(key: str, value: str) -> None:
    r = _get_redis()
    if r is None:
        return
    try:
        r.setex(key, _CACHE_TTL, value)
    except Exception:
        pass


# ─────────────────────────────────────────────────────────────────────
# Result formatting — keep prompt tokens minimal
# ─────────────────────────────────────────────────────────────────────

def _node_to_compact(n, *, include_body: bool = False) -> dict[str, Any]:
    """Trim AtlasNode to the fields a reasoner actually needs.

    `include_body=True` adds a `body` field with the cached source
    snippet (populated by the extractor, capped at ~40 lines). Default
    False keeps broad lookups cheap; callers opt in for "what does this
    function do?" follow-ups.
    """
    out = {
        "id": n.id,
        "kind": n.kind,
        "name": n.name,
        "project": n.project_id,
        "repo": n.repo_name,
        "file": n.file_path,
    }
    if n.line_start:
        out["line"] = n.line_start
        if n.line_end and n.line_end != n.line_start:
            out["line_end"] = n.line_end
    if n.signature:
        out["signature"] = n.signature[:240]
    # Surface a few high-value attrs (method/path for endpoints, ORM
    # for tables, etc.) WITHOUT dumping the full attrs blob — that
    # blows up token budgets on large repos.
    relevant = {"method", "path", "controller", "handler", "orm",
                "context", "framework", "function", "tables_referenced"}
    if n.attrs:
        kept = {k: v for k, v in n.attrs.items() if k in relevant}
        if kept:
            out["attrs"] = kept
        da = data_access_summary(n.attrs.get("data_access")) if n.kind == "endpoint" else None
        if da:
            out["data_access"] = da
    # Plan A (2026-05-26): inline body snippet. Only emit when both the
    # caller asked for it AND the extractor captured one — older rows
    # indexed before migration 056 return None and just get omitted.
    if include_body:
        snippet = getattr(n, "body_snippet", None)
        if snippet:
            out["body"] = snippet
    return out


def data_access_summary(da: Any, cap: int = 12) -> Optional[dict[str, Any]]:
    """Compact view of an endpoint's attrs.data_access (atlas.links): which
    tables the handler reads / writes (through its services, bounded depth),
    each with file:line evidence + confidence. status='unresolved' means the
    call graph could not be followed far enough to PROVE the tables - it is
    NOT evidence that the endpoint touches no data."""
    if not isinstance(da, dict) or not da.get("status"):
        return None
    tables = [t for t in (da.get("tables") or []) if isinstance(t, dict)]
    out: dict[str, Any] = {
        "status": da["status"],
        "reads": sorted({t.get("table") for t in tables if t.get("op") == "read" and t.get("table")}),
        "writes": sorted({t.get("table") for t in tables if t.get("op") == "write" and t.get("table")}),
        "evidence": [
            {"table": t.get("table"), "op": t.get("op"), "at": "%s:%s" % (t.get("file"), t.get("line")),
             "confidence": t.get("confidence"), **({"via": " > ".join(t["via"][-3:])} if t.get("via") else {})}
            for t in tables[:cap]
        ],
    }
    if len(tables) > cap:
        out["truncated"] = True
    if da["status"] == "unresolved":
        out["note"] = ("tables not provable from the call graph"
                       + (" (%s)" % da.get("reason") if da.get("reason") else "")
                       + " - verify with read_file before assuming none")
    return out


def _link_to_compact(link) -> dict[str, Any]:
    return {
        "id": link.id,
        "type": link.link_type,
        "src": link.src_atlas_id,
        "dst": link.dst_atlas_id,
        "confidence": float(link.confidence),
        "evidence": link.evidence,
    }


# ── Atlas-miss honesty (2026-06-25) ──────────────────────────────────
# Root cause of repeated bad specs: every query tool returned a bare
# {"count": 0} on a miss, INDISTINGUISHABLE from "this code doesn't
# exist." The analyzer read count:0 as "absent", wrote placeholder
# analysis or guessed a wrong fix, and the planner shipped it.
# (World Cup `payrequestoffers` — present at API.cs:543 but Atlas missed
# it → "code doesn't exist"; filterCourses — Atlas signatures only,
# budget exhausted → guessed a wrong backend change.)
#
# Atlas is a PARTIAL index: only .py/.cs/.ts extracted, files capped,
# extractor exceptions swallowed, embeddings/links best-effort. A miss
# therefore means "not in my map", NOT "not in the codebase". This
# envelope makes that explicit so the model falls back to ground truth
# (search_codebase / read_file) instead of concluding absence.
_ATLAS_MISS_NOTE = (
    "ATLAS_MISS: Atlas has no indexed entry matching this query. Atlas is "
    "a PARTIAL index (only Python/C#/TypeScript are extracted; large/"
    "generated files and unparseable files are skipped). A miss means "
    "NOT-INDEXED, which is NOT the same as 'does not exist in the code'. "
    "Do NOT conclude the symbol/endpoint/table is absent. Verify against "
    "ground truth with search_codebase (regex over the clone) or read_file "
    "BEFORE deciding it doesn't exist."
)


_ATLAS_TRUNCATED_NOTE = (
    "ATLAS_TRUNCATED: more matches exist than were returned (this is a "
    "deterministic first page, best matches first). The index is NOT "
    "exhausted - an item missing from this page may still exist. Narrow the "
    "query (exact name, kinds=[...], project_id) or verify with search_codebase."
)


def _with_miss_note(payload: dict[str, Any]) -> dict[str, Any]:
    """Attach an explicit miss signal when a query returned nothing, so
    the model never reads an empty Atlas result as 'code absent'.
    A capped result says so too (index_complete=False) - a truncated page
    must not read as the complete list either (2026-10-22 audit)."""
    if not payload.get("count"):
        payload["atlas_miss"] = True
        payload["index_complete"] = False
        payload["note"] = _ATLAS_MISS_NOTE
    elif payload.get("truncated"):
        payload["index_complete"] = False
        payload["note"] = _ATLAS_TRUNCATED_NOTE
    return payload


def _links_payload(rows: list, cap: int = 30) -> dict[str, Any]:
    """Cap at 30 — typical fan-out is <10; the cap protects against
    pathological cases (a 'users' table referenced by every project's every
    endpoint). The cap is REPORTED (total + truncated) so a capped page never
    reads as "these are all" (2026-10-22 audit)."""
    total = len(rows)
    page = rows[:cap]
    payload: dict[str, Any] = {
        "links": [_link_to_compact(r) for r in page],
        "count": len(page),
        "total": total,
        "truncated": total > len(page),
    }
    if total > len(page):
        payload["index_complete"] = False
        payload["note"] = (f"ATLAS_TRUNCATED: showing {len(page)} of {total} links "
                           "(highest confidence first). Pass link_type=... to narrow.")
    return payload


def _tables_with_access(tenant_id: str, workspace_id: str, rows: list, include_body: bool) -> list:
    tables_out = [_node_to_compact(r, include_body=include_body) for r in rows]
    try:
        _attach_accessed_by(tenant_id, workspace_id, rows, tables_out)
    except Exception as e:  # noqa: BLE001 - enrichment is best-effort
        _tlog.warning("atlas.tools accessed_by enrichment failed: %s", type(e).__name__)
    return tables_out


def _attach_accessed_by(tenant_id: str, workspace_id: str, rows: list, tables_out: list, cap: int = 15) -> None:
    """tables_out[i]['accessed_by'] = endpoints linked to rows[i] by
    endpoint_reads_table / endpoint_writes_table (one batch query each)."""
    ids = [r.id for r in rows][:10]
    if not ids:
        return
    links = [lk for lk in links_for_many(tenant_id, workspace_id=workspace_id, atlas_ids=ids)
             if lk.link_type in ("endpoint_reads_table", "endpoint_writes_table") and lk.dst_atlas_id in ids]
    if not links:
        return
    src_nodes = {n.id: n for n in nodes_by_ids(tenant_id, workspace_id=workspace_id,
                                                 ids=list({lk.src_atlas_id for lk in links}))}
    for i, r in enumerate(rows[:10]):
        acc = []
        for lk in links:
            if lk.dst_atlas_id != r.id:
                continue
            n = src_nodes.get(lk.src_atlas_id)
            if n is None or n.kind != "endpoint":
                continue
            ev = lk.evidence or {}
            acc.append({"endpoint": n.name, "endpoint_id": n.id, "project": n.project_id,
                        "op": "write" if lk.link_type == "endpoint_writes_table" else "read",
                        "at": "%s:%s" % (ev.get("file"), ev.get("line")), "confidence": float(lk.confidence)})
        if acc:
            acc.sort(key=lambda a: (-a["confidence"], a["endpoint"]))
            tables_out[i]["accessed_by"] = acc[:cap]
            if len(acc) > cap:
                tables_out[i]["accessed_by_total"] = len(acc)


# ─────────────────────────────────────────────────────────────────────
# Public factory
# ─────────────────────────────────────────────────────────────────────

def build_atlas_tools(tenant_id: str, workspace_id: str) -> list:
    """Return a list of @tool-decorated functions, all closed over
    the supplied tenant + workspace. Returns [] when either id is
    empty — refuses to register half-bound tools.
    """
    if not tenant_id or not workspace_id:
        print(
            "[atlas.tools] refusing to build tools — tenant_id/workspace_id missing",
            flush=True,
        )
        return []

    @tool
    def atlas_lookup(
        query: str,
        kinds: Optional[list[str]] = None,
        project_id: Optional[str] = None,
        include_body: bool = False,
    ) -> str:
        """Search the workspace's code atlas for nodes whose name matches a query.

        Use this BEFORE running grep or read_file — every reasoner
        sees the same atlas, populated at index time, so this is the
        canonical "what exists" lookup.

        Args:
            query: Substring to match against node name (case-insensitive).
            kinds: Filter by kind. Valid: file, function, class, endpoint,
                   db_table, db_query, route, caller, env_var, config.
                   Pass None to match any kind.
            project_id: Restrict to one project (optional).
            include_body: When True, each node carries a `body` field
                with the cached source snippet (~40 lines, captured at
                index time). Use this for "what does this function/class
                actually do?" follow-ups instead of cloning the repo +
                calling read_file. Keep False for broad lookups to
                stay cheap on tokens. Bodies are omitted automatically
                for nodes Atlas didn't snapshot (older index rows,
                kinds with no meaningful body).

        Returns:
            JSON: {"nodes": [...], "count": N, "truncated": bool}
        """
        args = {
            "query": query,
            "kinds": kinds,
            "project_id": project_id,
            "include_body": include_body,
        }
        ck = _cache_key(tenant_id, "atlas_lookup", args, workspace_id)
        cached = _cache_get(ck)
        if cached is not None:
            return cached
        rows = atlas_lookup_fn(
            tenant_id,
            workspace_id=workspace_id,
            name=query or None,
            kinds=kinds,
            project_id=project_id,
            limit=50,
        )
        out = json.dumps(_with_miss_note({
            "nodes": [_node_to_compact(r, include_body=include_body) for r in rows],
            "count": len(rows),
            "truncated": bool(getattr(rows, "partial", False)),
        }))
        _cache_set(ck, out)
        return out

    @tool
    def atlas_endpoint(
        path: str,
        method: Optional[str] = None,
        include_body: bool = False,
    ) -> str:
        """Find HTTP endpoint handlers across the workspace.

        Returns endpoint nodes (Python decorators, ASP.NET attributes)
        whose name or attrs.path matches. Useful when the user mentions
        a URL — atlas_endpoint('reports/learners') returns the file +
        line of the actual handler in every project that defines it.

        Args:
            path: URL path or substring (e.g. 'reports/learners',
                  '/v1/myquizzinfo'). Case-insensitive partial match.
            method: HTTP verb (GET/POST/PUT/DELETE). Optional.
            include_body: When True, each endpoint carries a `body`
                field with the cached handler source (~40 lines).
                Use this to inspect handler logic without cloning
                the repo.

        Each endpoint carries 'data_access' {status, reads, writes, evidence} when known.

        Returns:
            JSON: {"endpoints": [...], "count": N}
        """
        args = {"path": path, "method": method, "include_body": include_body}
        ck = _cache_key(tenant_id, "atlas_endpoint", args, workspace_id)
        cached = _cache_get(ck)
        if cached is not None:
            return cached
        rows = atlas_endpoint_lookup(
            tenant_id,
            workspace_id=workspace_id,
            path=path,
            method=method,
        )
        out = json.dumps(_with_miss_note({
            "endpoints": [_node_to_compact(r, include_body=include_body) for r in rows],
            "count": len(rows),
        }))
        _cache_set(ck, out)
        return out

    @tool
    def atlas_table(name: str, include_body: bool = False) -> str:
        """Find DB table definitions by EXACT name across all projects.

        This is the cross-project linkage tool: querying
        atlas_table('MAS_QUI_Attendance') returns rows from every
        project in the workspace that defines or references that
        table — typically multiple projects (one defines via EF
        DbSet, others reference via raw SQL).

        Args:
            name: Exact table name (case-sensitive). Use the schema-
                  free name — atlas stores 'MAS_QUI_Attendance' not
                  'dbo.MAS_QUI_Attendance'.
            include_body: When True, each row carries a `body` field
                with the cached column definitions / model class
                source. Useful for "what columns does this table
                have?" without opening the EF model file.

        Each table carries 'accessed_by' (endpoints that read/write it, file:line) when proven.

        Returns:
            JSON: {"tables": [...], "count": N}
        """
        args = {"name": name, "include_body": include_body}
        ck = _cache_key(tenant_id, "atlas_table", args, workspace_id)
        cached = _cache_get(ck)
        if cached is not None:
            return cached
        rows = atlas_table_lookup(
            tenant_id, workspace_id=workspace_id, name=name,
        )
        out = json.dumps(_with_miss_note({
            "tables": _tables_with_access(tenant_id, workspace_id, rows, include_body),
            "count": len(rows),
        }))
        _cache_set(ck, out)
        return out

    @tool
    def atlas_links(atlas_id: int, link_type: Optional[str] = None) -> str:
        """Get links touching a specific atlas node.

        Atlas links capture relationships across the workspace:
            endpoint_reads_table     endpoint or query reads a table
            endpoint_writes_table    same shape but a write (INSERT/UPDATE/DELETE)
            shares_table             two projects refer to the same table
            extends                  subclass → base class
            calls                    function → function (same project)
            imports                  file → file (same project)
            frontend_calls_endpoint  TS/JS file → backend endpoint

        Use atlas_links AFTER atlas_endpoint / atlas_table / atlas_lookup
        when you want "what else in the workspace touches this thing"
        OR a specific relationship type via `link_type`.

        Args:
            atlas_id: Numeric id of the atlas node.
            link_type: Restrict to ONE link type. None = any.

        Returns:
            JSON: {"links": [...], "count": N}
        """
        args = {"atlas_id": atlas_id, "link_type": link_type}
        ck = _cache_key(tenant_id, "atlas_links", args, workspace_id)
        cached = _cache_get(ck)
        if cached is not None:
            return cached
        rows = atlas_links_for(
            tenant_id,
            workspace_id=workspace_id,
            atlas_id=int(atlas_id),
            direction="any",
        )
        if link_type:
            # rows are AtlasLink dataclasses (slots), not dicts — use
            # attribute access. Was `r.get("link_type")` and crashed
            # production with `AttributeError: 'AtlasLink' has no .get`
            # whenever the LLM passed a link_type filter.
            rows = [r for r in rows if r.link_type == link_type]
        out = json.dumps(_links_payload(rows))
        _cache_set(ck, out)
        return out

    @tool
    def atlas_search(
        query: str,
        kinds: Optional[list[str]] = None,
        project_id: Optional[str] = None,
        k: int = 10,
    ) -> str:
        """Semantic search across the workspace's atlas. Use this when
        you don't know the exact symbol name — atlas_lookup is a
        substring match, atlas_search is a meaning-based search via
        embeddings + pgvector cosine distance.

        Examples (vs atlas_lookup):
          atlas_lookup('auth')          → nodes whose NAME contains "auth"
          atlas_search('user login')    → nodes about login regardless of name
          atlas_search('pair scoring')  → finds ScoreCalculationService etc.

        Args:
            query: Natural-language description of what you're looking for.
            kinds: Restrict to specific kinds. Valid: file, function,
                   class, endpoint, db_table, db_query, route, env_var,
                   config. None = any kind.
            project_id: Restrict to one project (optional).
            k: How many top matches to return (default 10, max 25).

        Returns:
            JSON: {"nodes": [...], "count": N, "method": "embedding"|"keyword_fallback"}
        """
        k = max(1, min(25, int(k or 10)))
        args = {"query": query, "kinds": kinds, "project_id": project_id, "k": k}
        ck = _cache_key(tenant_id, "atlas_search", args, workspace_id)
        cached = _cache_get(ck)
        if cached is not None:
            return cached
        # Try semantic search via Bedrock embeddings first.
        try:
            from atlas.db import tenant_cursor as _tc
            from atlas.embeddings import embed_text as _embed
            qvec = _embed(query, tenant_id=tenant_id)
        except Exception:
            qvec = None

        nodes_out: list = []
        # Three terminal `method` values, each tells operators a
        # different story:
        #   "embedding"            — vector search worked, results are
        #                            semantically ranked.
        #   "keyword_fallback"     — vector path skipped because we
        #                            couldn't generate the query
        #                            embedding (Bedrock down/throttled
        #                            or embeddings disabled). Expected
        #                            degradation; not a bug.
        #   "vector_path_failed"   — qvec WAS generated but the vector
        #                            SQL/conversion raised below. The
        #                            2026-06-07 incident shape — needs
        #                            investigation, never silent.
        # Tracking these distinctly lets `method` be the actionable
        # signal for the C5 ops report (forensics §C5).
        method = "keyword_fallback"
        if qvec is not None:
            try:
                emb_repr = "[" + ",".join(repr(float(x)) for x in qvec) + "]"
                _kind_filter = ""
                _kw_params: list = []
                if kinds:
                    _kind_filter += " AND kind = ANY(%s) "
                    _kw_params.append(list(kinds))
                if project_id:
                    _kind_filter += " AND project_id = %s "
                    _kw_params.append(project_id)
                # Phase 5A multi-vector: prefer description_embedding (the
                # LLM-summary vector — richer semantics about WHAT the
                # node does) when present, else fall back to the legacy
                # signature embedding. COALESCE on cosine distance
                # handles either side being NULL.
                # emb_repr appears twice — once for the score calc in
                # SELECT, once for the ORDER BY distance operator.
                _params = [emb_repr, emb_repr, tenant_id, workspace_id, *_kw_params,
                           emb_repr, emb_repr, k]
                # _row_to_node lives in atlas.db — imported here lazily
                # (matches the existing pattern at the top of this try
                # block) to keep the module import surface small.
                from atlas.db import _row_to_node
                with _tc(tenant_id) as cur:
                    cur.execute(
                        f"""
                        SELECT id, tenant_id, workspace_id, project_id,
                               repo_name, kind, name, file_path,
                               line_start, line_end, signature,
                               attrs_json, indexed_at, description,
                               1 - LEAST(
                                   COALESCE(description_embedding <=> %s::vector, 2),
                                   COALESCE(embedding             <=> %s::vector, 2)
                               ) AS score
                        FROM project_atlas
                        WHERE tenant_id = %s AND workspace_id = %s
                          AND (embedding IS NOT NULL OR description_embedding IS NOT NULL)
                          {_kind_filter}
                        ORDER BY LEAST(
                            COALESCE(description_embedding <=> %s::vector, 2),
                            COALESCE(embedding             <=> %s::vector, 2)
                        )
                        LIMIT %s
                        """,
                        _params,
                    )
                    cols = [d.name for d in cur.description]
                    rows = [dict(r) if isinstance(r, dict) else dict(zip(cols, r)) for r in cur.fetchall()]
                    if rows:
                        # 2026-06-07 incident fix: the keyword-fallback
                        # path (atlas_lookup_fn → _row_to_node) returns
                        # AtlasNode objects, which _node_to_compact
                        # reads via `n.id` / `n.kind` etc. The vector
                        # path used to pass raw dicts straight in,
                        # producing `'dict' object has no attribute 'id'`
                        # on every call (silently — the bare except
                        # below caught it and fell through to keyword).
                        # Convert here so both paths feed _node_to_compact
                        # the same shape. The `score` is per-row only,
                        # so we attach it to the compact dict (not the
                        # AtlasNode, which has no score field).
                        nodes_out = [{
                            **_node_to_compact(_row_to_node(r)),
                            "score": round(float(r.get("score") or 0), 3),
                        } for r in rows]
                        method = "embedding"
            except Exception as _se:
                # Promote to a higher-visibility log line (was a bare
                # print buried under 100K log lines/day, see 2026-06-07
                # forensics §C5). Includes the exception TYPE so an
                # operator can grep for `atlas_search vector path failed`
                # AND immediately see the class of failure.
                print(
                    f"[atlas.tools] ERROR atlas_search vector path failed: "
                    f"{type(_se).__name__}: {_se} (falling back to keyword)",
                    flush=True,
                )
                # Distinct from "keyword_fallback" (which means we
                # NEVER attempted the vector path). This value is the
                # operator-readable signal that something is wrong with
                # the vector pipeline itself — Bedrock returned an
                # embedding but the SQL/conversion afterwards blew up.
                method = "vector_path_failed"

        # Fallback to keyword if vector returned nothing (e.g.
        # embeddings not yet back-filled for this workspace, or the
        # vector path raised). NOTE: this DOES NOT overwrite `method`
        # back to "keyword_fallback" — operators reading `method` need
        # to see WHAT HAPPENED in the vector path (worked / never
        # attempted / failed), even when keyword saved the day for
        # the user. The customer never sees `method`; ops does.
        if not nodes_out:
            rows = atlas_lookup_fn(
                tenant_id, workspace_id=workspace_id,
                name=query, kinds=kinds, project_id=project_id, limit=k,
            )
            nodes_out = [_node_to_compact(r) for r in rows]

        out = json.dumps(_with_miss_note({
            "nodes": nodes_out, "count": len(nodes_out), "method": method,
        }))
        _cache_set(ck, out)
        return out

    @tool
    def atlas_topic(
        topic_label: Optional[str] = None,
        project_id: Optional[str] = None,
    ) -> str:
        """Phase 5B (2026-05-14): list topics in this workspace, or
        members of a specific topic.

        Atlas auto-discovers topical clusters (e.g. 'authentication',
        'billing', 'reports') from node embeddings + LLM labels.
        Use this when the customer's request is domain-level rather
        than code-level: "find the billing code" → atlas_topic('billing').

        Args:
            topic_label: When set, returns the nodes in that topic.
                         When None, returns the list of all topics.
            project_id: Optional — restrict topic members to one project.

        Returns:
            JSON. Without topic_label: {"topics": [{label, member_count, description}, ...]}.
            With topic_label:          {"topic": {...}, "nodes": [...], "count": N}.
        """
        args = {"topic_label": topic_label, "project_id": project_id}
        ck = _cache_key(tenant_id, "atlas_topic", args, workspace_id)
        cached = _cache_get(ck)
        if cached is not None:
            return cached
        from atlas.db import tenant_cursor as _tc
        with _tc(tenant_id) as cur:
            if not topic_label:
                cur.execute(
                    """
                    SELECT id, label, description, member_count
                    FROM atlas_topics
                    WHERE tenant_id = %s AND workspace_id = %s
                    ORDER BY member_count DESC
                    """,
                    (tenant_id, workspace_id),
                )
                topics = [{
                    "id": r["id"],
                    "label": r["label"],
                    "description": r["description"],
                    "member_count": r["member_count"],
                } for r in (cur.fetchall() or [])]
                out = json.dumps({"topics": topics, "count": len(topics)})
                _cache_set(ck, out)
                return out
            # Specific topic: pull its members.
            cur.execute(
                "SELECT id, label, description, member_count, top_node_ids "
                "FROM atlas_topics WHERE tenant_id = %s AND workspace_id = %s "
                "AND lower(label) = lower(%s) LIMIT 1",
                (tenant_id, workspace_id, topic_label),
            )
            t = cur.fetchone()
            if not t:
                return json.dumps({"topic": None, "nodes": [], "count": 0,
                                   "error": f"no topic '{topic_label}'"})
            args2 = [t["id"], tenant_id, workspace_id]
            extra = ""
            if project_id:
                extra = " AND project_id = %s "
                args2.append(project_id)
            cur.execute(
                f"""
                SELECT id, kind, name, file_path, line_start, project_id,
                       repo_name, description
                FROM project_atlas
                WHERE topic_id = %s AND tenant_id = %s AND workspace_id = %s {extra}
                ORDER BY kind, name
                LIMIT 200
                """,
                args2,
            )
            rows = [{
                "id": r["id"], "kind": r["kind"], "name": r["name"],
                "file_path": r["file_path"], "line_start": r["line_start"],
                "project_id": r["project_id"], "repo_name": r["repo_name"],
                "description": (r["description"] or "")[:240],
            } for r in (cur.fetchall() or [])]
            out = json.dumps({
                "topic": {"id": t["id"], "label": t["label"],
                          "description": t["description"],
                          "member_count": t["member_count"]},
                "nodes": rows,
                "count": len(rows),
            })
            _cache_set(ck, out)
            return out

    @tool
    def atlas_business_term(term: str) -> str:
        """Phase 5C (2026-05-14): resolve a customer-domain term to the
        code that implements it.

        Use this when the customer's message contains domain language
        rather than code-level identifiers — "renewal", "abandoned
        cart", "lead score", "opt-in". Atlas matches the term to a
        curated business_term node + returns every atlas node linked
        via the `mentions` edge.

        Args:
            term: The customer-domain term (case-insensitive).

        Returns:
            JSON: {"term": "...", "matches": [...], "count": N}.
            Falls back to atlas_search semantics if no curated term
            exists yet — useful for cold-start workspaces.
        """
        from atlas.db import tenant_cursor as _tc
        args = {"term": term}
        ck = _cache_key(tenant_id, "atlas_business_term", args, workspace_id)
        cached = _cache_get(ck)
        if cached is not None:
            return cached
        norm = (term or "").strip().lower()
        if not norm:
            return json.dumps({"term": term, "matches": [], "count": 0})

        with _tc(tenant_id) as cur:
            # 1) Curated path: business_term node + its `mentions` edges.
            cur.execute(
                """
                SELECT id, description
                FROM project_atlas
                WHERE tenant_id = %s AND workspace_id = %s AND kind = 'business_term'
                  AND lower(name) = %s LIMIT 1
                """,
                (tenant_id, workspace_id, norm),
            )
            term_row = cur.fetchone()
            if term_row:
                cur.execute(
                    """
                    SELECT pa.id, pa.kind, pa.name, pa.file_path,
                           pa.line_start, pa.project_id, pa.description,
                           l.confidence
                    FROM project_atlas_links l
                    JOIN project_atlas pa ON pa.id = l.dst_atlas_id
                    WHERE l.src_atlas_id = %s AND l.link_type = 'mentions'
                      AND l.tenant_id = %s AND l.workspace_id = %s
                      AND pa.tenant_id = %s
                    ORDER BY l.confidence DESC LIMIT 25
                    """,
                    (term_row["id"], tenant_id, workspace_id, tenant_id),
                )
                matches = [{
                    "id": r["id"], "kind": r["kind"], "name": r["name"],
                    "file_path": r["file_path"],
                    "line_start": r["line_start"],
                    "project_id": r["project_id"],
                    "description": (r["description"] or "")[:240],
                    "confidence": float(r["confidence"] or 0),
                } for r in (cur.fetchall() or [])]
                out = json.dumps({
                    "term": norm,
                    "definition": (term_row["description"] or "")[:300],
                    "matches": matches, "count": len(matches),
                    "source": "curated",
                })
                _cache_set(ck, out)
                return out

        # 2) Cold-start path: no curated term → semantic search fallback.
        # Reuses atlas_search behavior. Slightly lower precision but
        # immediate value when the glossary hasn't been bootstrapped.
        from atlas.glossary import match_term_to_atlas_nodes
        rows = match_term_to_atlas_nodes(
            norm, tenant_id=tenant_id, workspace_id=workspace_id, k=12,
        )
        # Drop low-confidence rows so cold-start fallback isn't noise.
        rows = [r for r in rows if float(r.get("score") or 0) >= 0.45]
        matches = [{
            "id": r["id"], "kind": r["kind"], "name": r["name"],
            "file_path": r["file_path"], "project_id": r["project_id"],
            "description": (r.get("description") or "")[:240],
            "confidence": float(r.get("score") or 0),
        } for r in rows]
        out = json.dumps({
            "term": norm, "matches": matches, "count": len(matches),
            "source": "semantic_fallback",
        })
        _cache_set(ck, out)
        return out

    return [atlas_lookup, atlas_endpoint, atlas_table, atlas_links,
            atlas_search, atlas_topic, atlas_business_term]
