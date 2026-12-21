"""atlas.linker — cross-project link discovery.

Phase 3. Reads atlas nodes within ONE workspace and writes
project_atlas_links rows for relationships across DIFFERENT projects.
Two link discovery passes:

  1. shares_table — exact-name db_table matches between projects.
     Confidence 1.0 when both nodes have orm-typed attrs (EF + Django,
     EF + EF, etc.); 0.9 when one side comes from a regex parse.

  2. endpoint_reads_table — for each db_query node (Python's raw-SQL
     extractor flags these with tables_referenced=[...]), match each
     referenced table name against db_table nodes in OTHER projects
     and link the QUERY to the TABLE. Confidence is exact-match 1.0
     for now; embedding-fuzzy comes in Phase 3b.

The linker NEVER reads or writes outside the supplied tenant_id —
all DB access goes through atlas.db.tenant_cursor() so RLS enforces
even if a future bug forgot the workspace filter.

This module is invoked by the indexer AFTER every repo in a workspace
finishes its per-repo extraction pass. Idempotent: re-running on the
same workspace UPDATEs existing links (via the unique constraint on
src + dst + link_type).
"""
from __future__ import annotations

import logging
from typing import Any

from . import db as adb

_log = logging.getLogger("atlas.linker")


def link_workspace(tenant_id: str, workspace_id: str) -> dict[str, int]:
    """Run all link-discovery passes for one workspace.

    Returns a count summary so callers can log + surface to admins:
      {"shares_table": N, "endpoint_reads_table": M, "errors": K}
    """
    if not tenant_id or not workspace_id:
        raise ValueError("linker: tenant_id + workspace_id required")

    summary = {
        "shares_table": 0,
        "endpoint_reads_table": 0,
        "endpoint_writes_table": 0,
        "extends": 0,
        "calls": 0,
        "imports": 0,
        "frontend_calls_endpoint": 0,
        "errors": 0,
    }
    try:
        summary["shares_table"] = _link_shared_tables(tenant_id, workspace_id)
    except Exception as e:  # noqa: BLE001
        print(f"[atlas.linker] shares_table pass failed: {e}", flush=True)
        summary["errors"] += 1

    try:
        reads, writes = _link_query_to_table(tenant_id, workspace_id)
        summary["endpoint_reads_table"] = reads
        summary["endpoint_writes_table"] = writes
    except Exception as e:  # noqa: BLE001
        print(f"[atlas.linker] query→table pass failed: {e}", flush=True)
        summary["errors"] += 1

    # 2026-10-24: endpoint -> table edges from the call-graph analyser
    # (atlas.links; attrs.data_access on endpoint nodes). Before this, every
    # endpoint_*_table link originated from a db_query node - never an endpoint.
    try:
        er, ew, unmatched = _link_endpoints_to_tables(tenant_id, workspace_id)
        summary["endpoint_reads_table"] += er
        summary["endpoint_writes_table"] += ew
        summary["endpoint_links_read"] = er
        summary["endpoint_links_write"] = ew
        summary["endpoint_links_unmatched"] = unmatched
    except Exception as e:  # noqa: BLE001
        _log.warning("atlas.linker endpoint->table pass failed: %s", e)
        summary["errors"] += 1

    # Phase 2B: extends (class inheritance edges) — uses existing
    # attrs.bases on class nodes.
    try:
        summary["extends"] = _link_extends(tenant_id, workspace_id)
    except Exception as e:  # noqa: BLE001
        print(f"[atlas.linker] extends pass failed: {e}", flush=True)
        summary["errors"] += 1

    # Phase 2A: calls (function→function intra-project) — uses
    # attrs.calls_to (added by extractors in Phase 2).
    try:
        summary["calls"] = _link_calls(tenant_id, workspace_id)
    except Exception as e:  # noqa: BLE001
        print(f"[atlas.linker] calls pass failed: {e}", flush=True)
        summary["errors"] += 1

    # Phase 2C: imports (file→file module edges) — uses attrs.imports
    # on file nodes.
    try:
        summary["imports"] = _link_imports(tenant_id, workspace_id)
    except Exception as e:  # noqa: BLE001
        print(f"[atlas.linker] imports pass failed: {e}", flush=True)
        summary["errors"] += 1

    # Phase 2E: frontend_calls_endpoint — uses attrs.http_calls on file
    # nodes (TypeScript/JS files emit a list of {method, url} from
    # fetch/axios/HttpClient/gql discovery).
    try:
        summary["frontend_calls_endpoint"] = _link_frontend_to_endpoint(
            tenant_id, workspace_id,
        )
    except Exception as e:  # noqa: BLE001
        print(f"[atlas.linker] frontend_calls_endpoint pass failed: {e}", flush=True)
        summary["errors"] += 1

    return summary


def _link_shared_tables(tenant_id: str, workspace_id: str) -> int:
    """Find db_table nodes with the same `name` across DIFFERENT
    projects in the workspace. Emit one shares_table link per
    pair (deduped by atlas_id ordering: smaller id is src)."""
    upserted = 0
    with adb.tenant_cursor(tenant_id) as cur:
        # Pull all db_table nodes in this workspace, grouped by name
        # to find names with rows in 2+ projects.
        cur.execute(
            """
            SELECT name, array_agg(json_build_object(
                       'id', id, 'project_id', project_id, 'attrs', attrs_json
                   )) AS rows
            FROM project_atlas
            WHERE workspace_id = %s AND kind = 'db_table'
            GROUP BY name
            HAVING COUNT(DISTINCT project_id) >= 2
            """,
            (workspace_id,),
        )
        groups = cur.fetchall() or []

    for g in groups:
        rows = g["rows"] or []
        # Deduplicate by (atlas_id) and split into per-project lists.
        # We emit links between EVERY pair of distinct projects holding
        # this table — typical case is 2 projects (1 link), occasionally
        # more (e.g. 3 microservices sharing one schema = 3 pairs).
        by_id = {r["id"]: r for r in rows}
        sorted_rows = sorted(by_id.values(), key=lambda r: r["id"])
        for i, src in enumerate(sorted_rows):
            for dst in sorted_rows[i + 1:]:
                if src["project_id"] == dst["project_id"]:
                    # Multiple table nodes within ONE project — same
                    # name in different files. Phase 1 disallows
                    # intra-project links; skip without error.
                    continue
                try:
                    confidence = _confidence_for_pair(src, dst)
                    adb.upsert_link(
                        tenant_id,
                        workspace_id=workspace_id,
                        src_atlas_id=src["id"],
                        dst_atlas_id=dst["id"],
                        link_type="shares_table",
                        confidence=confidence,
                        evidence={
                            "match": "exact-name",
                            "name": g["name"],
                        },
                    )
                    upserted += 1
                except ValueError:
                    # Defensive — same-project pair was skipped above,
                    # but if a future schema change adds rows the
                    # workspace check might still fire. Don't crash.
                    continue
    return upserted


def _link_query_to_table(tenant_id: str, workspace_id: str) -> tuple[int, int]:
    """For each db_query node with attrs.tables_referenced, find
    db_table nodes whose name matches a referenced table and emit
    endpoint_reads_table OR endpoint_writes_table depending on the
    query verb.

    Phase 2D (2026-05-14): split read vs write. SQL verb in
    attrs.verb (set by extractor) → INSERT/UPDATE/DELETE/MERGE = write,
    everything else = read. If verb is missing (legacy rows or extractor
    didn't tag), derive from signature prefix.

    Cross-project AND intra-project: shipping intra-project links too —
    intra-project query→table is just as useful for "what tables does
    this code touch" reasoning. The earlier "cross-project only" rule
    came from a confused boundary read.
    """
    reads_upserted = 0
    writes_upserted = 0
    with adb.tenant_cursor(tenant_id) as cur:
        # All db_query nodes that have non-empty tables_referenced.
        cur.execute(
            """
            SELECT id, project_id, attrs_json
            FROM project_atlas
            WHERE workspace_id = %s
              AND kind = 'db_query'
              AND jsonb_array_length(
                    COALESCE(attrs_json->'tables_referenced', '[]'::jsonb)
                  ) > 0
            """,
            (workspace_id,),
        )
        queries = cur.fetchall() or []

        # All db_table nodes in this workspace, indexed by name.
        cur.execute(
            """
            SELECT id, project_id, name
            FROM project_atlas
            WHERE workspace_id = %s AND kind = 'db_table'
            """,
            (workspace_id,),
        )
        tables = cur.fetchall() or []

    by_name: dict[str, list[dict]] = {}
    for t in tables:
        by_name.setdefault(t["name"], []).append(t)

    for q in queries:
        attrs = q["attrs_json"] or {}
        if isinstance(attrs, str):
            import json as _j
            try:
                attrs = _j.loads(attrs)
            except Exception:
                attrs = {}
        refs = attrs.get("tables_referenced") or []
        # Detect write vs read. Prefer explicit `attrs.verb`; fall back to
        # peeking at the signature.
        verb = (attrs.get("verb") or "").upper()
        if not verb:
            sig = (q.get("signature") or "").lstrip().upper()
            if sig.startswith("INSERT"):
                verb = "INSERT"
            elif sig.startswith("UPDATE"):
                verb = "UPDATE"
            elif sig.startswith("DELETE"):
                verb = "DELETE"
            elif sig.startswith("MERGE"):
                verb = "MERGE"
            else:
                verb = "SELECT"
        is_write = verb in ("INSERT", "UPDATE", "DELETE", "MERGE")
        link_type = "endpoint_writes_table" if is_write else "endpoint_reads_table"
        for table_name in refs:
            for t in by_name.get(table_name, []):
                try:
                    adb.upsert_link(
                        tenant_id,
                        workspace_id=workspace_id,
                        src_atlas_id=q["id"],
                        dst_atlas_id=t["id"],
                        link_type=link_type,
                        confidence=1.0,
                        evidence={
                            "match": "exact-name",
                            "table": table_name,
                            "verb": verb,
                            "intra_project": t["project_id"] == q["project_id"],
                        },
                    )
                    if is_write:
                        writes_upserted += 1
                    else:
                        reads_upserted += 1
                except ValueError:
                    continue
    return reads_upserted, writes_upserted


# ── Phase 2 new linker passes ─────────────────────────────────────────────


def _link_extends(tenant_id: str, workspace_id: str) -> int:
    """Class inheritance edges. Reads attrs.bases on every class node,
    matches each base name to a class node anywhere in the workspace,
    emits an `extends` link from subclass → base.

    Cross-project hits are valuable (one project's controller extends a
    base controller defined in a shared library project)."""
    upserted = 0
    with adb.tenant_cursor(tenant_id) as cur:
        cur.execute(
            """
            SELECT id, project_id, name, attrs_json
            FROM project_atlas
            WHERE workspace_id = %s AND kind = 'class'
            """,
            (workspace_id,),
        )
        classes = cur.fetchall() or []

    # Index classes by bare name for fast lookup.
    by_name: dict[str, list[dict]] = {}
    for c in classes:
        by_name.setdefault(c["name"], []).append(c)

    for cls in classes:
        attrs = cls["attrs_json"] or {}
        if isinstance(attrs, str):
            import json as _j
            try:
                attrs = _j.loads(attrs)
            except Exception:
                attrs = {}
        bases = attrs.get("bases") or []
        for base in bases:
            # Strip generic params and namespaces — "List<Foo>" → "List";
            # "MyNs.Bar" → "Bar". Heuristic, not perfect; good enough
            # because we only link if the bare name matches a class node.
            bare = str(base).strip()
            bare = bare.split("<", 1)[0]
            bare = bare.rsplit(".", 1)[-1]
            for target in by_name.get(bare, []):
                if target["id"] == cls["id"]:
                    continue  # don't self-link
                try:
                    adb.upsert_link(
                        tenant_id,
                        workspace_id=workspace_id,
                        src_atlas_id=cls["id"],
                        dst_atlas_id=target["id"],
                        link_type="extends",
                        confidence=0.9 if "." in str(base) else 1.0,
                        evidence={"base_text": str(base)[:80]},
                    )
                    upserted += 1
                except ValueError:
                    continue
    return upserted


def _link_calls(tenant_id: str, workspace_id: str) -> int:
    """Function→function call graph WITHIN a project. Reads attrs.calls_to
    on each function node and matches each callee name against function
    nodes in the SAME project.

    Cross-project calls are intentionally NOT linked here — they're
    almost always false positives without import resolution (two
    projects both have `format_date`; calling one from the other is
    rare and looks identical to local calls without compiler-level
    name resolution). Future work could add cross-project edges
    with confidence < 0.7."""
    upserted = 0
    with adb.tenant_cursor(tenant_id) as cur:
        cur.execute(
            """
            SELECT id, project_id, name, attrs_json
            FROM project_atlas
            WHERE workspace_id = %s AND kind = 'function'
            """,
            (workspace_id,),
        )
        funcs = cur.fetchall() or []

    # Index functions by (project_id, name) so we can scope calls to
    # same-project lookups cheaply.
    by_key: dict[tuple[str, str], list[dict]] = {}
    for f in funcs:
        by_key.setdefault((f["project_id"], f["name"]), []).append(f)

    for fn in funcs:
        attrs = fn["attrs_json"] or {}
        if isinstance(attrs, str):
            import json as _j
            try:
                attrs = _j.loads(attrs)
            except Exception:
                attrs = {}
        calls = attrs.get("calls_to") or []
        if not isinstance(calls, list):
            continue
        for callee in calls:
            bare = str(callee).strip()
            if not bare or len(bare) > 200:
                continue
            # Strip "obj.method()" → "method"
            bare = bare.split("(", 1)[0].rsplit(".", 1)[-1]
            for target in by_key.get((fn["project_id"], bare), []):
                if target["id"] == fn["id"]:
                    continue
                try:
                    adb.upsert_link(
                        tenant_id,
                        workspace_id=workspace_id,
                        src_atlas_id=fn["id"],
                        dst_atlas_id=target["id"],
                        link_type="calls",
                        confidence=0.85,  # name-only match, no type info
                        evidence={"callee": str(callee)[:80]},
                    )
                    upserted += 1
                except ValueError:
                    continue
    return upserted


def _link_imports(tenant_id: str, workspace_id: str) -> int:
    """File→file import edges. Reads attrs.imports on each file node
    (list of module paths the file imports) and tries to resolve each
    to another file node in the same project."""
    upserted = 0
    with adb.tenant_cursor(tenant_id) as cur:
        cur.execute(
            """
            SELECT id, project_id, name AS file_path, attrs_json
            FROM project_atlas
            WHERE workspace_id = %s AND kind = 'file'
            """,
            (workspace_id,),
        )
        files = cur.fetchall() or []

    # Index files by (project_id, basename-stem) and by relative path
    # for resolution attempts.
    import os as _os
    by_stem: dict[tuple[str, str], list[dict]] = {}
    for f in files:
        stem = _os.path.basename(f["file_path"]).rsplit(".", 1)[0]
        by_stem.setdefault((f["project_id"], stem.lower()), []).append(f)

    for f in files:
        attrs = f["attrs_json"] or {}
        if isinstance(attrs, str):
            import json as _j
            try:
                attrs = _j.loads(attrs)
            except Exception:
                attrs = {}
        imports = attrs.get("imports") or []
        if not isinstance(imports, list):
            continue
        for imp in imports:
            s = str(imp).strip()
            if not s or len(s) > 300:
                continue
            # Best-effort module-name normalization:
            #   "./foo/bar"  →  "bar"
            #   "foo/bar.ts" → "bar"
            #   "@app/x/y"   → "y"
            mod = s.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
            mod = mod.rsplit(".", 1)[0]
            mod = mod.strip().lower()
            if not mod:
                continue
            for target in by_stem.get((f["project_id"], mod), []):
                if target["id"] == f["id"]:
                    continue
                try:
                    adb.upsert_link(
                        tenant_id,
                        workspace_id=workspace_id,
                        src_atlas_id=f["id"],
                        dst_atlas_id=target["id"],
                        link_type="imports",
                        confidence=0.8,  # name match, no path resolution
                        evidence={"import_text": s[:120]},
                    )
                    upserted += 1
                except ValueError:
                    continue
    return upserted


def _link_frontend_to_endpoint(tenant_id: str, workspace_id: str) -> int:
    """Frontend HTTP calls → backend endpoint edges. Reads attrs.http_calls
    on file nodes (list of {method, url} the file makes) and matches the
    url against backend endpoint nodes' attrs.path.

    Pattern match is lenient — partial path containment in either
    direction handles trailing-slash, /api prefix differences, and
    parameter placeholders (`/users/{id}` vs `/users/123`).
    """
    upserted = 0
    with adb.tenant_cursor(tenant_id) as cur:
        cur.execute(
            """
            SELECT id, project_id, name AS file_path, attrs_json
            FROM project_atlas
            WHERE workspace_id = %s AND kind = 'file'
            """,
            (workspace_id,),
        )
        files = cur.fetchall() or []
        cur.execute(
            """
            SELECT id, project_id, name, attrs_json
            FROM project_atlas
            WHERE workspace_id = %s AND kind = 'endpoint'
            """,
            (workspace_id,),
        )
        endpoints = cur.fetchall() or []

    # Normalize endpoint paths for matching: lowercase, strip leading/
    # trailing /, replace {param}/<param>/:param with __P__ to make
    # parametric paths match concrete URLs.
    import re as _re
    def _norm(p: str) -> str:
        p = (p or "").lower().strip("/").strip()
        p = _re.sub(r"\{[^}]+\}|<[^>]+>|:[a-zA-Z_]\w*", "__P__", p)
        return p

    ep_index: list[tuple[str, dict]] = []
    for e in endpoints:
        a = e["attrs_json"] or {}
        if isinstance(a, str):
            import json as _j
            try:
                a = _j.loads(a)
            except Exception:
                a = {}
        path = a.get("path") or e["name"]
        ep_index.append((_norm(str(path)), e))

    for f in files:
        attrs = f["attrs_json"] or {}
        if isinstance(attrs, str):
            import json as _j
            try:
                attrs = _j.loads(attrs)
            except Exception:
                attrs = {}
        http_calls = attrs.get("http_calls") or []
        if not isinstance(http_calls, list):
            continue
        for call in http_calls:
            if not isinstance(call, dict):
                continue
            call_url = _norm(str(call.get("url") or ""))
            if not call_url:
                continue
            call_method = (call.get("method") or "").upper()
            for ep_path, ep in ep_index:
                if not ep_path:
                    continue
                # Bidirectional containment: handles /api prefix + suffix
                # differences. Either path is a substring of the other.
                if ep_path == call_url or ep_path in call_url or call_url in ep_path:
                    # Method filter when both have one.
                    ep_method = ""
                    e_attrs = ep["attrs_json"] or {}
                    if isinstance(e_attrs, str):
                        import json as _j
                        try:
                            e_attrs = _j.loads(e_attrs)
                        except Exception:
                            e_attrs = {}
                    ep_method = (e_attrs.get("method") or "").upper()
                    # Method-strict filter — drop when both sides
                    # specify a method and they disagree. Skipped
                    # when EITHER side is "ANY" (Phase 8b 2026-05-17:
                    # the API-path-literal extractor emits method=ANY
                    # because it can't determine the verb from a bare
                    # path string used via service indirection).
                    if (call_method and ep_method
                            and call_method != "ANY" and ep_method != "ANY"
                            and call_method != ep_method):
                        continue
                    try:
                        adb.upsert_link(
                            tenant_id,
                            workspace_id=workspace_id,
                            src_atlas_id=f["id"],
                            dst_atlas_id=ep["id"],
                            link_type="frontend_calls_endpoint",
                            confidence=0.85 if ep_path == call_url else 0.7,
                            evidence={
                                "frontend_url": str(call.get("url") or "")[:160],
                                "endpoint_path": str(ep_path)[:160],
                                "method": call_method or ep_method,
                            },
                        )
                        upserted += 1
                    except ValueError:
                        continue
    return upserted


def _confidence_for_pair(a: dict[str, Any], b: dict[str, Any]) -> float:
    """Empirical confidence — based on what evidence each side carries.

    Both sides typed with an ORM (Django Model / EF DbContext / SQLAlchemy
    Base) → 1.0. One regex-only side → 0.9. (No evidence at all
    → 0.7 reserved for future fuzzy passes.)
    """
    a_attrs = a.get("attrs") or {}
    b_attrs = b.get("attrs") or {}
    if isinstance(a_attrs, str):
        import json as _j
        try:
            a_attrs = _j.loads(a_attrs)
        except Exception:
            a_attrs = {}
    if isinstance(b_attrs, str):
        import json as _j
        try:
            b_attrs = _j.loads(b_attrs)
        except Exception:
            b_attrs = {}
    a_orm = a_attrs.get("orm")
    b_orm = b_attrs.get("orm")
    if a_orm and b_orm:
        return 1.0
    return 0.9


_ENDPOINT_LINK_TYPES = ("endpoint_reads_table", "endpoint_writes_table")


def _as_dict(v: Any) -> dict:
    if isinstance(v, str):
        import json as _j
        try:
            v = _j.loads(v)
        except ValueError as e:
            _log.debug("atlas.linker bad data_access json: %s", e)
            return {}
    return v if isinstance(v, dict) else {}


def _link_endpoints_to_tables(tenant_id: str, workspace_id: str) -> tuple[int, int, int]:
    """endpoint --endpoint_reads_table / endpoint_writes_table--> db_table.

    Source of truth = attrs.data_access.tables on endpoint nodes (written by the
    route pass from atlas.links: handler -> services -> data access, with
    file:line evidence). Each access is matched to db_table nodes by entity
    name, physical table name, DbSet property or attrs.table (case-insensitive),
    same project first, then a unique match elsewhere in the workspace.
    Endpoint-sourced edges the analyser no longer proves are deleted, so a
    re-index never leaves stale endpoint->table claims behind.
    Returns (reads, writes, unmatched_accesses)."""
    with adb.tenant_cursor(tenant_id) as cur:
        cur.execute(
            """
            SELECT id, project_id, name, attrs_json->'data_access' AS da
            FROM project_atlas
            WHERE workspace_id = %s AND kind = 'endpoint'
              AND attrs_json ? 'data_access'
            """,
            (workspace_id,),
        )
        endpoints = cur.fetchall() or []
        cur.execute(
            """
            SELECT id, project_id, name, attrs_json->>'property' AS prop,
                   attrs_json->>'table' AS tbl, attrs_json->>'class' AS cls
            FROM project_atlas
            WHERE workspace_id = %s AND kind = 'db_table'
            """,
            (workspace_id,),
        )
        tables = cur.fetchall() or []
        ep_ids = [e["id"] for e in endpoints]
        existing = []
        if ep_ids:
            cur.execute(
                """
                SELECT id, src_atlas_id, dst_atlas_id, link_type
                FROM project_atlas_links
                WHERE workspace_id = %s AND src_atlas_id = ANY(%s)
                  AND link_type IN ('endpoint_reads_table', 'endpoint_writes_table')
                """,
                (workspace_id, ep_ids),
            )
            existing = cur.fetchall() or []

    by_key: dict[tuple, list[dict]] = {}
    for t in tables:
        for k in {t.get("name"), t.get("prop"), t.get("tbl"), t.get("cls")}:
            if k:
                by_key.setdefault((t["project_id"], str(k).lower()), []).append(t)
                by_key.setdefault(("*", str(k).lower()), []).append(t)

    def match(project_id: str, acc: dict) -> list[dict]:
        keys = [str(x).lower() for x in (acc.get("entity"), acc.get("table")) if x]
        for k in keys:
            hit = by_key.get((project_id, k))
            if hit:
                return hit[:3]
        for k in keys:
            hit = by_key.get(("*", k)) or []
            projects = {h["project_id"] for h in hit}
            if len(projects) == 1:
                return hit[:3]
        return []

    desired: dict[tuple, tuple] = {}
    unmatched = 0
    for e in endpoints:
        da = _as_dict(e.get("da"))
        for acc in (da.get("tables") or [])[:60]:
            if not isinstance(acc, dict):
                continue
            hits = match(e["project_id"], acc)
            if not hits:
                unmatched += 1
                continue
            lt = "endpoint_writes_table" if acc.get("op") == "write" else "endpoint_reads_table"
            for t in hits:
                conf = float(acc.get("confidence") or 0.8)
                if t["project_id"] != e["project_id"]:
                    conf *= 0.9
                key = (e["id"], t["id"], lt)
                if key in desired and desired[key][0] >= conf:
                    continue
                desired[key] = (round(min(1.0, max(0.0, conf)), 3), {
                    "match": "endpoint-call-graph",
                    "table": acc.get("table"), "entity": acc.get("entity") or "",
                    "op": acc.get("op"), "file": acc.get("file"), "line": acc.get("line"),
                    "source": acc.get("source"), "via": (acc.get("via") or [])[:6],
                    "intra_project": t["project_id"] == e["project_id"],
                    "analyzer": da.get("analyzer") or "atlas.links/1",
                })

    stale = [x["id"] for x in existing if (x["src_atlas_id"], x["dst_atlas_id"], x["link_type"]) not in desired]
    if stale:
        with adb.tenant_cursor(tenant_id) as cur:
            cur.execute("DELETE FROM project_atlas_links WHERE id = ANY(%s)", (stale,))

    reads = writes = 0
    for (src, dst, lt), (conf, ev) in desired.items():
        try:
            adb.upsert_link(tenant_id, workspace_id=workspace_id, src_atlas_id=src, dst_atlas_id=dst,
                            link_type=lt, confidence=conf, evidence=ev)
        except ValueError as e:
            _log.debug("atlas.linker endpoint link skipped %s->%s: %s", src, dst, e)
            continue
        if lt == "endpoint_writes_table":
            writes += 1
        else:
            reads += 1
    return reads, writes, unmatched
