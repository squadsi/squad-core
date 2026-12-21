"""Atlas DB layer — tenant-scoped reads + writes.

Every public function takes `tenant_id` as the first positional
argument. Writes set the Postgres session variable
`squadcode.tenant_id` before any SQL touches `project_atlas` /
`project_atlas_links`. The RLS policies in migration 036 use
`current_setting('squadcode.tenant_id', true)`, so a cursor that
never set the variable sees zero rows. Fail closed.

Defense in depth:
  1. EXPLICIT `tenant_id = %s` in every read/delete WHERE clause — the actual
     enforcement in prod (R9.3, 2026-10-24): the prod app role is a member
     of rds_superuser and row_security_active('project_atlas') is FALSE for
     it, so the RLS policy below does NOT filter its queries. Pinned by
     tests/test_atlas_tenant_filters.py (static + fake-cursor) and the
     integration test in tests/test_atlas_tenancy.py.
  2. RLS at the DB layer (effective only for roles RLS applies to)
  3. App-layer assertions: tenant_id non-empty on every call
  4. Cross-workspace link rejection: explicit check before INSERT

Embeddings are optional (SQ_EMBEDDINGS_PROVIDER, default off = keyword
search only). When on, vectors are vector(N) with N = SQ_EMBEDDINGS_DIM
(default 1024; atlas/vector_schema.py, alembic 115). Any provider works:
an OpenAI-compatible endpoint, a local Ollama, or Bedrock. After a size
change run `python -m tools.embeddings reindex`. Never store a
wrong-length vector — the column refuses.
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from typing import Any, Iterable, Optional

import db as _db

from .models import AtlasKind, AtlasLink, AtlasLinkType, AtlasNode

# ─────────────────────────────────────────────────────────────────────
# Tenant-scoped cursor — the gateway every atlas operation uses
# ─────────────────────────────────────────────────────────────────────

@contextmanager
def tenant_cursor(tenant_id: str):
    """Cursor with `squadcode.tenant_id` set for the transaction.

    `SET LOCAL` lives only until COMMIT/ROLLBACK, which matches the
    lifetime of one `db.get_cursor()` block — the connection then
    returns to the pool clean of any tenant scoping. Next caller
    must SET LOCAL its own tenant_id (or hit RLS and see nothing).

    Raises ValueError if tenant_id is blank — defense in depth on
    top of the schema's CHECK constraint.
    """
    if not tenant_id or not tenant_id.strip():
        raise ValueError("atlas: tenant_id is required and must be non-empty")
    with _db.get_cursor() as cur:
        # set_config(name, value, is_local)
        cur.execute(
            "SELECT set_config('squadcode.tenant_id', %s, true)",
            (tenant_id,),
        )
        yield cur


def _row_to_node(r: dict) -> AtlasNode:
    attrs = r.get("attrs_json") or {}
    if isinstance(attrs, str):
        try:
            attrs = json.loads(attrs)
        except Exception:
            attrs = {}
    return AtlasNode(
        id=r["id"],
        tenant_id=r["tenant_id"],
        workspace_id=r["workspace_id"],
        project_id=r["project_id"],
        repo_name=r["repo_name"],
        kind=r["kind"],
        name=r["name"],
        file_path=r["file_path"],
        line_start=r.get("line_start"),
        line_end=r.get("line_end"),
        signature=r.get("signature"),
        attrs=attrs,
        embedding=None,  # never round-trip the vector — too big + not needed by callers
        indexed_at=r.get("indexed_at"),
        body_snippet=r.get("body_snippet"),
    )


def _row_to_link(r: dict) -> AtlasLink:
    ev = r.get("evidence_json") or {}
    if isinstance(ev, str):
        try:
            ev = json.loads(ev)
        except Exception:
            ev = {}
    return AtlasLink(
        id=r["id"],
        tenant_id=r["tenant_id"],
        workspace_id=r["workspace_id"],
        src_atlas_id=r["src_atlas_id"],
        dst_atlas_id=r["dst_atlas_id"],
        link_type=r["link_type"],
        confidence=float(r["confidence"]),
        evidence=ev,
        created_at=r.get("created_at"),
    )


_NODE_COLS = (
    "id, tenant_id, workspace_id, project_id, repo_name, "
    "kind, name, file_path, line_start, line_end, signature, "
    "attrs_json, indexed_at, body_snippet"
)
_LINK_COLS = (
    "id, tenant_id, workspace_id, src_atlas_id, dst_atlas_id, "
    "link_type, confidence, evidence_json, created_at"
)


# ─────────────────────────────────────────────────────────────────────
# Writes
# ─────────────────────────────────────────────────────────────────────

_SUMMARIZE_KINDS = frozenset({
    "function", "class", "endpoint", "db_table", "db_query",
    "project_summary", "workspace_summary",
})


def _existing_summary_if_unchanged(
    tenant_id: str,
    *,
    workspace_id: str,
    project_id: str,
    kind: str,
    name: str,
    file_path: str,
    line_start: Optional[int],
    body_snippet: str,
) -> Optional[dict]:
    """Return {'description': ...} for an existing atlas node ONLY when its
    stored `body_snippet` exactly matches `body_snippet` (i.e. the source
    the summary is derived from is unchanged) AND it already has a
    description. Used to skip re-summarizing unchanged nodes on re-index.
    Returns None if no row, body changed, or no stored description. Matches
    the uq_atlas_node conflict key (COALESCE(line_start,0)). Best-effort —
    raises nothing the caller can't swallow."""
    with tenant_cursor(tenant_id) as cur:
        cur.execute(
            """
            SELECT description, body_snippet
            FROM project_atlas
            WHERE tenant_id = %s AND workspace_id = %s AND project_id = %s
              AND kind = %s AND name = %s AND file_path = %s
              AND COALESCE(line_start, 0) = COALESCE(%s, 0)
            """,
            (tenant_id, workspace_id, project_id, kind, name, file_path,
             line_start),
        )
        row = cur.fetchone()
    if not row:
        return None
    stored_desc = row.get("description") if isinstance(row, dict) else row[0]
    stored_body = row.get("body_snippet") if isinstance(row, dict) else row[1]
    if not stored_desc:
        return None
    if (stored_body or "") != (body_snippet or ""):
        return None  # source changed → must re-summarize
    return {"description": stored_desc}


def _embedding_exists_for_identity(
    tenant_id: str,
    *,
    workspace_id: str,
    project_id: str,
    kind: str,
    name: str,
    file_path: str,
    line_start: Optional[int],
    signature: Optional[str],
) -> bool:
    """True when the existing atlas row already has an identity embedding
    AND its stored `signature` matches — i.e. the embed input
    (kind|name|file_path|signature, see atlas/embeddings._compose_node_text)
    is byte-identical, so re-embedding would produce the same vector.
    Twin of _existing_summary_if_unchanged for the IDENTITY vector: kind,
    name, file_path (+ line) are already the conflict key, so signature is
    the only embed input that can drift on a re-index. Best-effort — the
    caller swallows any failure and falls back to embedding."""
    with tenant_cursor(tenant_id) as cur:
        cur.execute(
            """
            SELECT (embedding IS NOT NULL) AS has_emb, signature
            FROM project_atlas
            WHERE tenant_id = %s AND workspace_id = %s AND project_id = %s
              AND kind = %s AND name = %s AND file_path = %s
              AND COALESCE(line_start, 0) = COALESCE(%s, 0)
            """,
            (tenant_id, workspace_id, project_id, kind, name, file_path,
             line_start),
        )
        row = cur.fetchone()
    if not row:
        return False
    has_emb = row.get("has_emb") if isinstance(row, dict) else row[0]
    stored_sig = row.get("signature") if isinstance(row, dict) else row[1]
    return bool(has_emb) and (stored_sig or "") == (signature or "")


def _line_shifted_prior(
    tenant_id: str,
    *,
    workspace_id: str,
    project_id: str,
    kind: str,
    name: str,
    file_path: str,
    line_start: Optional[int],
    signature: Optional[str],
    body_snippet: Optional[str],
) -> Optional[dict]:
    """The SAME symbol's row at a DIFFERENT line (2026-10-29).

    The upsert conflict key includes line_start, so an edit near the top of a
    big file shifts every symbol below it onto a NEW row — and both re-index
    skips above (keyed on the exact line) missed, re-running a Haiku summary +
    two embedding calls per symbol, sequentially. v1API ReportsService.cs: one
    2-file delta spent 15+ min there (931 s for 3 files at 13:05), the next was
    killed mid-pass. The embed input is kind|name|file|signature and the
    summary is derived from the body — neither contains the line — so the
    shifted row's vectors/summary are exactly what we would recompute.
    Returns {emb, description, demb, signature, body_snippet} (vectors as
    pgvector text) or None. Best-effort, never raises."""
    try:
        with tenant_cursor(tenant_id) as cur:
            cur.execute(
                """
                SELECT embedding::text AS emb, description,
                       description_embedding::text AS demb, signature, body_snippet
                FROM project_atlas
                WHERE tenant_id = %s AND workspace_id = %s AND project_id = %s
                  AND kind = %s AND name = %s AND file_path = %s
                  AND COALESCE(line_start, 0) <> COALESCE(%s, 0)
                ORDER BY (COALESCE(signature, '') = COALESCE(%s, '')) DESC,
                         (COALESCE(body_snippet, '') = COALESCE(%s, '')) DESC,
                         abs(COALESCE(line_start, 0) - COALESCE(%s, 0))
                LIMIT 1
                """,
                (tenant_id, workspace_id, project_id, kind, name, file_path,
                 line_start, signature, body_snippet, line_start),
            )
            row = cur.fetchone()
    except Exception as _ls_err:  # noqa: BLE001
        from observability.logging import get_logger as _gl
        _gl("atlas.db").debug("lineshift lookup failed: %s", str(_ls_err)[:120])
        return None
    if not row or not isinstance(row, dict):
        return None
    return row


def _redact_node_fields(file_path: str, *, name: str, signature: Optional[str],
                        description: Optional[str], body_snippet: Optional[str],
                        attrs: Optional[dict[str, Any]]):
    """Secret-redact every customer-derived text field of an atlas node."""
    from security.secret_redactor import redact_obj, redact_text
    return (
        redact_text(name),
        redact_text(signature, path=file_path),
        redact_text(description, path=file_path),
        redact_text(body_snippet, path=file_path),
        redact_obj(attrs, path=file_path) if attrs else attrs,
    )


def upsert_node(
    tenant_id: str,
    *,
    workspace_id: str,
    project_id: str,
    repo_name: str,
    kind: AtlasKind,
    name: str,
    file_path: str,
    line_start: Optional[int] = None,
    line_end: Optional[int] = None,
    signature: Optional[str] = None,
    attrs: Optional[dict[str, Any]] = None,
    embedding: Optional[list[float]] = None,
    auto_embed: bool = True,
    description: Optional[str] = None,
    description_embedding: Optional[list[float]] = None,
    auto_summarize: bool = True,
    body_snippet: Optional[str] = None,
) -> AtlasNode:
    """Upsert one atlas node. Conflict key matches uq_atlas_node in
    migration 036: (tenant_id, workspace_id, project_id, kind, name,
    file_path, COALESCE(line_start, 0)).

    `embedding` must be EMBED_DIM floats (currently 1024 — see
    atlas/embeddings.py) or None. The column is vector(1024) so the
    DB will reject any other length — we don't pre-validate because
    malformed embeddings should fail loud, not silently truncate.

    `auto_embed=True` (default) computes an embedding (configured provider) from
    (kind, name, file_path, signature) when `embedding` is not passed.
    Failures are tolerated — node still upserts with embedding=NULL.
    Set auto_embed=False on bulk paths that compute embeddings in
    batches outside this function (back-fill scripts).

    Phase 5A (2026-05-14) — multi-vector + LLM summaries:
      • `description` is an LLM-generated 1-3 sentence summary of what
        the node IS / DOES. Stored in project_atlas.description.
      • `description_embedding` is the embedding of the summary.
        Stored in project_atlas.description_embedding. atlas_search
        prefers this when present (richer semantics than the
        identity-only embedding).
      • `auto_summarize=True` calls Haiku to generate the summary
        when none provided, AND embeds it. Skipped for kinds that
        don't have a template (file/route/env_var/config/caller).
        Set False on bulk paths that batch-summarize separately.
    """
    if not workspace_id or not project_id:
        raise ValueError("atlas: workspace_id and project_id are required")
    # Secret redaction (2026-10-26): every text field is redacted BEFORE the
    # embed / summarize / skip-lookups below, so neither the row, the
    # embeddings nor the summary LLM ever see a credential. Config files
    # (appsettings*.json, .env*, *.config …) get every value masked.
    name, signature, description, body_snippet, attrs = _redact_node_fields(
        file_path, name=name, signature=signature, description=description,
        body_snippet=body_snippet, attrs=attrs)
    attrs_json = json.dumps(attrs or {})
    _shift_cache: dict = {}

    def _shifted() -> Optional[dict]:
        if "row" not in _shift_cache:
            _shift_cache["row"] = _line_shifted_prior(
                tenant_id, workspace_id=workspace_id, project_id=project_id,
                kind=kind, name=name, file_path=file_path, line_start=line_start,
                signature=signature, body_snippet=body_snippet)
        return _shift_cache["row"]

    _emb_text: Optional[str] = None
    _desc_emb_text: Optional[str] = None
    if embedding is None and auto_embed:
        # Re-index skip (live 2026-07-20): the identity embedding is a pure
        # function of (kind, name, file_path, signature). On a re-index the
        # extractor calls this for EVERY node, and each auto-embed is a
        # sequential ~0.5-1s embedding round-trip — a 3204-file repo spent
        # 34 MINUTES here while clone took 5s and parsing 6s, blocking the
        # customer's spec behind "indexing" after every merged PR. When the
        # stored row already has a vector and the signature is unchanged,
        # skip the call — the upsert's COALESCE(EXCLUDED.embedding,
        # project_atlas.embedding) keeps the stored vector. Same pattern
        # as the 2026-06-15 summary skip right below.
        _skip_embed = False
        try:
            _skip_embed = _embedding_exists_for_identity(
                tenant_id, workspace_id=workspace_id, project_id=project_id,
                kind=kind, name=name, file_path=file_path,
                line_start=line_start, signature=signature,
            )
        except Exception as _sk_err:
            from observability.logging import get_logger as _gl
            _gl("atlas.db").warning(
                "embed-skip lookup failed (embedding anyway): %s",
                str(_sk_err)[:160],
            )
            _skip_embed = False
        if not _skip_embed:
            _sh = _shifted()
            if (_sh and _sh.get("emb")
                    and (_sh.get("signature") or "") == (signature or "")):
                _emb_text = str(_sh["emb"])  # same identity, moved line → same vector
                _skip_embed = True
        if not _skip_embed:
            try:
                from atlas.embeddings import embed_node as _embed
                embedding = _embed(
                    kind=kind, name=name, file_path=file_path,
                    signature=signature,
                    tenant_id=tenant_id, project_id=project_id,
                )
            except Exception:
                embedding = None
    emb_repr = None
    if embedding is not None:
        # pgvector accepts the literal '[v1,v2,...]' format as a string.
        emb_repr = "[" + ",".join(repr(float(x)) for x in embedding) + "]"
    elif _emb_text:
        emb_repr = _emb_text

    # Phase 5A: LLM summary + summary embedding (multi-vector).
    #
    # Re-index skip (2026-06-15): on a RE-index, the extractor calls this
    # for every node with description=None, which would re-run the summary
    # LLM (and its embed) for nodes whose code is unchanged — pure wasted
    # work (the summary would be byte-identical). Before summarizing, look
    # up the existing row: if it already has a description AND the
    # body_snippet is unchanged, REUSE the stored description + its
    # embedding and skip both LLM calls. Keyed on body_snippet (the actual
    # source the summary is derived from), so a real code change still
    # refreshes. Best-effort: any lookup failure falls through to
    # summarizing as before.
    _reused_description = False
    if (description is None and auto_summarize and kind in _SUMMARIZE_KINDS
            and body_snippet is not None):
        try:
            _existing = _existing_summary_if_unchanged(
                tenant_id, workspace_id=workspace_id, project_id=project_id,
                kind=kind, name=name, file_path=file_path,
                line_start=line_start, body_snippet=body_snippet,
            )
        except Exception:
            _existing = None
        if _existing and _existing.get("description"):
            description = _existing["description"]
            # Reuse the stored summary verbatim AND skip re-embedding it:
            # leaving description_embedding=None means EXCLUDED.description_
            # embedding is NULL, so the SQL COALESCE keeps the row's existing
            # embedding. (Don't pull the stored vector into Python — it's a
            # pgvector string, not list[float], and we don't need it.)
            _reused_description = True
    if (description is None and auto_summarize and kind in _SUMMARIZE_KINDS
            and not _reused_description and body_snippet is not None):
        _sh = _shifted()
        if (_sh and _sh.get("description")
                and (_sh.get("body_snippet") or "") == (body_snippet or "")):
            description = _sh["description"]
            _desc_emb_text = str(_sh["demb"]) if _sh.get("demb") else None
            _reused_description = True
    if (description is None and auto_summarize and kind in _SUMMARIZE_KINDS
            and not _reused_description):
        try:
            from atlas.summaries import summarize_node as _summarize
            description = _summarize(
                kind=kind, name=name, file_path=file_path,
                signature=signature, attrs=attrs,
                tenant_id=tenant_id, project_id=project_id,
            )
            if not description:
                description = None
        except Exception:
            description = None
    if (description and description_embedding is None and auto_embed
            and not _reused_description):
        try:
            from atlas.summaries import embed_summary as _embed_sum
            description_embedding = _embed_sum(
                description,
                tenant_id=tenant_id, project_id=project_id,
            )
        except Exception:
            description_embedding = None
    desc_emb_repr = None
    if description_embedding is not None:
        desc_emb_repr = "[" + ",".join(
            repr(float(x)) for x in description_embedding
        ) + "]"
    elif _desc_emb_text:
        desc_emb_repr = _desc_emb_text

    with tenant_cursor(tenant_id) as cur:
        cur.execute(
            f"""
            INSERT INTO project_atlas (
                tenant_id, workspace_id, project_id, repo_name,
                kind, name, file_path, line_start, line_end,
                signature, attrs_json, embedding,
                description, description_embedding, summary_generated_at,
                body_snippet
            ) VALUES (
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb,
                {'%s::vector' if emb_repr is not None else 'NULL'},
                %s,
                {'%s::vector' if desc_emb_repr is not None else 'NULL'},
                {'NOW()' if description else 'NULL'},
                %s
            )
            ON CONFLICT (tenant_id, workspace_id, project_id, kind,
                         name, file_path, COALESCE(line_start, 0))
            DO UPDATE SET
                line_end    = EXCLUDED.line_end,
                signature   = EXCLUDED.signature,
                attrs_json  = EXCLUDED.attrs_json,
                embedding   = COALESCE(EXCLUDED.embedding, project_atlas.embedding),
                description = COALESCE(EXCLUDED.description, project_atlas.description),
                description_embedding = COALESCE(
                    EXCLUDED.description_embedding,
                    project_atlas.description_embedding
                ),
                summary_generated_at = CASE
                    WHEN EXCLUDED.description IS NOT NULL THEN NOW()
                    ELSE project_atlas.summary_generated_at
                END,
                -- COALESCE: an extractor that doesn't capture snippets
                -- (legacy or partial-pass) shouldn't clobber a snippet
                -- written by a previous pass. New non-null snippets win.
                body_snippet = COALESCE(EXCLUDED.body_snippet, project_atlas.body_snippet),
                indexed_at  = NOW()
            RETURNING {_NODE_COLS}
            """,
            (
                tenant_id, workspace_id, project_id, repo_name,
                kind, name, file_path, line_start, line_end,
                signature, attrs_json,
                *([emb_repr] if emb_repr is not None else []),
                description,
                *([desc_emb_repr] if desc_emb_repr is not None else []),
                body_snippet,
            ),
        )
        row = cur.fetchone()
    return _row_to_node(row)


def upsert_link(
    tenant_id: str,
    *,
    workspace_id: str,
    src_atlas_id: int,
    dst_atlas_id: int,
    link_type: AtlasLinkType,
    confidence: float = 1.0,
    evidence: Optional[dict[str, Any]] = None,
) -> AtlasLink:
    """Upsert an atlas link (intra- OR cross-project).

    Defense-in-depth checks BEFORE the INSERT (RLS would also catch
    these, but we'd rather raise a clear ValueError than a confusing
    'no rows' silence):

      1. src + dst nodes exist AND belong to the same tenant
      2. src + dst belong to the SAME workspace_id
      3. src + dst are NOT the same node (no self-loops)

    The `tenant_id` argument here MUST match the tenant_id of both
    nodes (RLS won't let you read or write rows owned by another
    tenant anyway, but we also assert it explicitly).

    ── 2026-06-02 fix ──
    Pre-fix this function raised ValueError for ANY same-project pair
    (a Phase-1-only restriction left in by mistake when Phase 2 shipped
    intra-project link types: `calls`, `extends`, `imports`). The five
    Phase-2 link writers in `atlas.linker` all wrap their `upsert_link`
    in `except ValueError: continue` to skip self-loops, which silently
    swallowed every same-project upsert. Net effect: customer .NET +
    Angular projects had ZERO call-graph links in `project_atlas_links`
    (only `shares_table`, `endpoint_reads_table`, `frontend_calls_endpoint`
    survived because those are inherently cross-project). With the graph
    empty, `execution_capsule.build_execution_capsule` returned
    `read_first=0, facts=0` for every milestone — executor had no Atlas
    grounding to use, fell back to bash-grep + dotnet build, and a
    3-todo single-project spec took 80+ minutes. The intra-project gate
    is removed; only the self-loop check + workspace/tenant integrity
    checks remain.
    """
    if src_atlas_id == dst_atlas_id:
        raise ValueError("atlas: a link's src and dst must be different nodes")
    if not workspace_id:
        raise ValueError("atlas: workspace_id is required")
    if not (0.0 <= float(confidence) <= 1.0):
        raise ValueError("atlas: confidence must be in [0.0, 1.0]")

    from security.secret_redactor import redact_obj as _redact_obj
    ev_json = json.dumps(_redact_obj(evidence or {}))

    with tenant_cursor(tenant_id) as cur:
        # Look up both endpoints, explicitly tenant-scoped (RLS does not
        # apply to the prod app role) — other tenants' nodes are invisible.
        cur.execute(
            f"SELECT {_NODE_COLS} FROM project_atlas "
            "WHERE tenant_id = %s AND id = ANY(%s)",
            (tenant_id, [src_atlas_id, dst_atlas_id]),
        )
        rows = cur.fetchall() or []
        by_id = {r["id"]: r for r in rows}
        src = by_id.get(src_atlas_id)
        dst = by_id.get(dst_atlas_id)
        if src is None or dst is None:
            raise ValueError(
                "atlas: src or dst node not found (or not owned by this tenant)"
            )
        if src["workspace_id"] != dst["workspace_id"]:
            raise ValueError(
                "atlas: src and dst must be in the same workspace "
                f"(src={src['workspace_id']}, dst={dst['workspace_id']})"
            )
        if src["workspace_id"] != workspace_id:
            raise ValueError(
                "atlas: link.workspace_id must match its endpoints' workspace"
            )
        # Intra-project links (function `calls` function, class `extends`
        # class, file `imports` file) are now allowed — see the 2026-06-02
        # fix note in this function's docstring.

        cur.execute(
            f"""
            INSERT INTO project_atlas_links (
                tenant_id, workspace_id, src_atlas_id, dst_atlas_id,
                link_type, confidence, evidence_json
            ) VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb)
            ON CONFLICT (tenant_id, src_atlas_id, dst_atlas_id, link_type)
            DO UPDATE SET
                confidence    = EXCLUDED.confidence,
                evidence_json = EXCLUDED.evidence_json
            RETURNING {_LINK_COLS}
            """,
            (
                tenant_id, workspace_id, src_atlas_id, dst_atlas_id,
                link_type, confidence, ev_json,
            ),
        )
        row = cur.fetchone()
    return _row_to_link(row)


def delete_project(tenant_id: str, *, project_id: str) -> int:
    """Cascade-delete every atlas row for a project — used by reindex.

    Returns the count of nodes deleted. Links cascade automatically
    via FK ON DELETE CASCADE.
    """
    with tenant_cursor(tenant_id) as cur:
        cur.execute(
            "DELETE FROM project_atlas WHERE tenant_id = %s AND project_id = %s",
            (tenant_id, project_id),
        )
        return cur.rowcount or 0


def delete_stale_nodes_after_pass(
    tenant_id: str,
    *,
    workspace_id: str,
    project_id: str,
    file_paths: Iterable[str],
    before: Any,
    keep_kinds: Iterable[str] = (),
) -> int:
    """Ghost-node delta-delete (2026-08-11 line audit, Subsystem 2 #1).

    Delete rows for the given files whose `indexed_at` predates this reindex
    pass — the line-shifted GHOSTS (the uq_atlas_node conflict key includes
    COALESCE(line_start,0), so a symbol that MOVES lines upserts a brand-new row
    and orphans the old one) plus symbols removed from the file. Every CURRENT
    symbol was re-upserted during the pass (upsert_node bumps indexed_at=NOW()
    on conflict), so `indexed_at < pass_start` isolates exactly the stale rows.
    Links cascade via FK ON DELETE CASCADE.

    SAFETY (why this can't lose live data):
      • `file_paths` must be ONLY files the caller FULLY re-indexed this pass
        (extractor didn't crash AND every node upserted cleanly). A partial or
        failed file is excluded by the caller, so its rows are never pruned —
        a half-finished reindex prunes nothing.
      • `before` is a DB-side timestamp captured at pass start; scoping the
        delete to `< before` can only ever touch rows NOT refreshed this pass.
      • Refuses empty `file_paths` / None `before` (would broaden the scope).

    Returns the number of rows deleted.
    """
    fps = [p for p in (file_paths or []) if p]
    if not fps or before is None:
        return 0
    keep = [k for k in (keep_kinds or ()) if k]
    with tenant_cursor(tenant_id) as cur:
        cur.execute(
            """
            DELETE FROM project_atlas
            WHERE tenant_id = %s
              AND workspace_id = %s
              AND project_id = %s
              AND file_path = ANY(%s)
              AND indexed_at < %s
              AND NOT (kind = ANY(%s))
            """,
            (tenant_id, workspace_id, project_id, fps, before, keep),
        )
        return cur.rowcount or 0


def delete_nodes_for_files(
    tenant_id: str,
    *,
    workspace_id: str,
    project_id: str,
    repo_name: str,
    file_paths: Iterable[str],
) -> int:
    """Remove every atlas row for files that no longer exist (delta: deleted in
    git) or are no longer indexable (grew past the size cap / unreadable). Before
    2026-10-22 a delta re-index only cleared FTS chunks for deleted files, so
    their atlas nodes (routes included) lived forever. Links cascade via FK."""
    fps = sorted({p for p in (file_paths or []) if p})
    if not fps:
        return 0
    with tenant_cursor(tenant_id) as cur:
        cur.execute(
            """
            DELETE FROM project_atlas
            WHERE tenant_id = %s AND workspace_id = %s AND project_id = %s
              AND repo_name = %s AND file_path = ANY(%s)
            """,
            (tenant_id, workspace_id, project_id, repo_name, fps),
        )
        return cur.rowcount or 0


def delete_stale_endpoints_after_pass(
    tenant_id: str,
    *,
    workspace_id: str,
    project_id: str,
    repo_name: str,
    before: Any,
) -> int:
    """Repo-wide endpoint prune after a COMPLETE route-resolver pass.

    The route resolver re-derives the whole repo's route table on every index
    pass (full or delta) and re-upserts every endpoint (indexed_at=NOW()), so any
    endpoint row of this repo older than the pass start is no longer served:
    a deleted/renamed controller, a route whose controller-level prefix changed,
    a file that grew past the cap. Caller guarantees completeness (resolver saw
    every route-candidate file and did not crash); `before=None` → no-op."""
    if before is None:
        return 0
    with tenant_cursor(tenant_id) as cur:
        cur.execute(
            """
            DELETE FROM project_atlas
            WHERE tenant_id = %s AND workspace_id = %s AND project_id = %s
              AND repo_name = %s AND kind = 'endpoint' AND indexed_at < %s
            """,
            (tenant_id, workspace_id, project_id, repo_name, before),
        )
        return cur.rowcount or 0


# ─────────────────────────────────────────────────────────────────────
# Reads
# ─────────────────────────────────────────────────────────────────────

# Atlas-accuracy audit (2026-10-22): enumerating reads used `LIMIT 500` with NO
# ORDER BY — v1API has 542 endpoint rows, so an arbitrary 42 vanished on every
# read and callers could not tell. Enumerators are now COMPLETE by default
# (bounded only by a safety ceiling), deterministically ordered, and a read that
# does hit its bound comes back as a `TruncatedList` (`.partial == True`) so
# callers can say "index incomplete" instead of implying absence.
_READ_CEILING = 50_000


class TruncatedList(list):
    """A read that hit its row bound — more rows exist than were returned."""
    partial = True


def is_truncated(rows: Any) -> bool:
    return bool(getattr(rows, "partial", False))


def _bounded(rows: list, bound: int) -> list:
    """rows were fetched with LIMIT bound+1: more than bound -> TruncatedList."""
    if len(rows) > bound:
        from observability.logging import get_logger as _gl
        _gl("atlas.db").warning("atlas_read_truncated", rows=len(rows), bound=bound)
        return TruncatedList(rows[:bound])
    return rows


def _resolve_bound(limit: Optional[int], legacy: int) -> int:
    if limit is not None:
        return max(1, int(limit))
    return _READ_CEILING

def lookup(
    tenant_id: str,
    *,
    workspace_id: str,
    name: Optional[str] = None,
    kinds: Optional[Iterable[AtlasKind]] = None,
    project_id: Optional[str] = None,
    limit: int = 50,
) -> list[AtlasNode]:
    """Generic node lookup. Filters compose with AND.

    Phase 1: keyword + kind + project filtering only. Embedding
    similarity search lands in Phase 4 once extractors populate
    embeddings — until then the column is mostly NULL.
    """
    clauses = ["tenant_id = %s", "workspace_id = %s"]
    args: list[Any] = [tenant_id, workspace_id]
    if name:
        clauses.append("name ILIKE %s")
        args.append(f"%{name}%")
    if kinds:
        clauses.append("kind = ANY(%s)")
        args.append(list(kinds))
    if project_id:
        clauses.append("project_id = %s")
        args.append(project_id)

    where = " AND ".join(clauses)
    bound = max(1, int(limit))
    # Deterministic, relevance-first order (was `indexed_at DESC` — a re-index
    # reshuffled which 50 of N matches a caller saw): exact name, then prefix,
    # then shorter names, then a stable tiebreak. bound+1 detects truncation.
    order_args: list[Any] = []
    if name:
        order = ("(lower(name) = lower(%s)) DESC, (lower(name) LIKE lower(%s)) DESC, "
                 "length(name), name, file_path, line_start NULLS LAST, id")
        order_args = [name, f"{name}%"]
    else:
        order = "kind, name, file_path, line_start NULLS LAST, id"
    args.extend(order_args)
    args.append(bound + 1)

    with tenant_cursor(tenant_id) as cur:
        cur.execute(
            f"""
            SELECT {_NODE_COLS}
            FROM project_atlas
            WHERE {where}
            ORDER BY {order}
            LIMIT %s
            """,
            tuple(args),
        )
        rows = cur.fetchall() or []
    return _bounded([_row_to_node(r) for r in rows], bound)


def semantic(
    tenant_id: str,
    *,
    workspace_id: str,
    query: str,
    kinds: Optional[Iterable[AtlasKind]] = None,
    project_id: Optional[str] = None,
    k: int = 10,
) -> list[AtlasNode]:
    """Meaning-based node lookup — embed `query` (configured provider) and return the
    top-k nodes by pgvector cosine distance (description_embedding preferred,
    signature embedding fallback). Complements `lookup` (substring ILIKE +
    recency): a todo that names an entity the keyword extractor misses still
    grounds semantically (2026-08-11 line audit, Subsystem 2 #5).

    Fail-open by construction: returns [] when embeddings are unavailable
    (Bedrock down / not indexed) so callers degrade to keyword grounding.
    Mirrors the proven atlas_search cosine SQL (atlas/tools.py).
    """
    if not (tenant_id and workspace_id and query):
        return []
    k = max(1, min(25, int(k or 10)))
    # Single fail-open guard: embeddings unavailable (Bedrock down / not
    # indexed) OR a vector-SQL error → return [] and let the caller degrade to
    # keyword grounding. Fleet-wide embedding health is tracked separately
    # (Subsystem 2 #7 coverage metric), not by logging every miss here.
    try:
        from .embeddings import embed_text as _embed
        qvec = _embed(query, tenant_id=tenant_id, project_id=project_id)
        if qvec is None:
            return []
        emb = "[" + ",".join(repr(float(x)) for x in qvec) + "]"
        clauses = [
            "tenant_id = %s",
            "workspace_id = %s",
            "(embedding IS NOT NULL OR description_embedding IS NOT NULL)",
        ]
        args: list[Any] = [tenant_id, workspace_id]
        if kinds:
            clauses.append("kind = ANY(%s)")
            args.append(list(kinds))
        if project_id:
            clauses.append("project_id = %s")
            args.append(project_id)
        order = ("LEAST(COALESCE(description_embedding <=> %s::vector, 2), "
                 "COALESCE(embedding <=> %s::vector, 2))")
        with tenant_cursor(tenant_id) as cur:
            cur.execute(
                f"""
                SELECT {_NODE_COLS}
                FROM project_atlas
                WHERE {' AND '.join(clauses)}
                ORDER BY {order}
                LIMIT %s
                """,
                tuple(args) + (emb, emb, k),
            )
            rows = cur.fetchall() or []
        return [_row_to_node(r) for r in rows]
    except Exception:
        return []


def nodes_in_files(
    tenant_id: str,
    *,
    workspace_id: str,
    file_paths: Iterable[str],
    project_id: Optional[str] = None,
    limit: int = 200,
) -> list[AtlasNode]:
    """All atlas nodes whose `file_path` is in the given set.

    Used by the Execution Capsule generator (atlas.execution_capsule)
    to find what's IN the planner's allow-listed files so it can
    traverse `links_for(...)` and derive read_first + atlas_facts.

    Empty `file_paths` returns []. Path comparison is exact (atlas
    extractors store repo-relative POSIX paths — same shape the
    planner emits).
    """
    paths = [p for p in (file_paths or []) if p]
    if not paths:
        return []
    clauses = ["tenant_id = %s", "workspace_id = %s", "file_path = ANY(%s)"]
    args: list[Any] = [tenant_id, workspace_id, paths]
    if project_id:
        clauses.append("project_id = %s")
        args.append(project_id)
    where = " AND ".join(clauses)
    bound = max(1, int(limit))
    args.append(bound + 1)
    with tenant_cursor(tenant_id) as cur:
        cur.execute(
            f"""
            SELECT {_NODE_COLS}
            FROM project_atlas
            WHERE {where}
            ORDER BY file_path, line_start NULLS LAST, id
            LIMIT %s
            """,
            tuple(args),
        )
        rows = cur.fetchall() or []
    return _bounded([_row_to_node(r) for r in rows], bound)


def nodes_by_ids(
    tenant_id: str,
    *,
    workspace_id: str,
    ids: Iterable[int],
) -> list[AtlasNode]:
    """Nodes for an explicit id set (link-neighbour resolution). Replaces the
    execution capsule's `lookup(project, limit=500)` + filter, which silently
    lost every neighbour outside an arbitrary 500-node slice of the project."""
    want = sorted({int(i) for i in (ids or [])})
    if not want:
        return []
    with tenant_cursor(tenant_id) as cur:
        cur.execute(
            f"""
            SELECT {_NODE_COLS}
            FROM project_atlas
            WHERE tenant_id = %s AND workspace_id = %s AND id = ANY(%s)
            ORDER BY id
            """,
            (tenant_id, workspace_id, want),
        )
        rows = cur.fetchall() or []
    return [_row_to_node(r) for r in rows]


def project_file_paths(
    tenant_id: str,
    *,
    workspace_id: str,
    project_id: str,
) -> list[str]:
    """Every distinct indexed file path of a project (deterministic order;
    TruncatedList past the read ceiling). Replaces planner grounding's
    `lookup(project, limit=2000)` node sample, which covered a fraction of a
    20k-node project's files."""
    if not project_id:
        return []
    bound = _READ_CEILING
    with tenant_cursor(tenant_id) as cur:
        cur.execute(
            """
            SELECT DISTINCT file_path
            FROM project_atlas
            WHERE tenant_id = %s AND workspace_id = %s AND project_id = %s
              AND file_path IS NOT NULL
            ORDER BY file_path
            LIMIT %s
            """,
            (tenant_id, workspace_id, project_id, bound + 1),
        )
        rows = cur.fetchall() or []
    paths = [(r.get("file_path") if isinstance(r, dict) else r[0]) for r in rows]
    return _bounded([p for p in paths if p], bound)


def _http_calls_from_attrs(attrs: Any) -> list[dict[str, str]]:
    """Extract normalized {method, url} dicts from a file node's
    `attrs_json` (which psycopg may hand back as a dict OR a JSON
    string). Pure + total — never raises. Mirrors how the linker reads
    `attrs.http_calls` (linker.py)."""
    if isinstance(attrs, str):
        try:
            attrs = json.loads(attrs)
        except Exception:
            return []
    if not isinstance(attrs, dict):
        return []
    calls = attrs.get("http_calls")
    if not isinstance(calls, list):
        return []
    out: list[dict[str, str]] = []
    for c in calls:
        if not isinstance(c, dict):
            continue
        url = str(c.get("url") or "").strip()
        if not url:
            continue
        out.append({"method": str(c.get("method") or "").upper(), "url": url})
    return out


def http_calls_for(
    tenant_id: str,
    *,
    workspace_id: str,
    project_id: str,
    limit: Optional[int] = None,
) -> list[dict[str, str]]:
    """Every outbound HTTP call a project's code makes, as {method, url},
    read from `attrs.http_calls` on `kind='file'` nodes (where the
    extractor stores them — extractors/__init__.py `_scan_http_calls`).

    This is the CONSUMER side's source of truth: for a "X doesn't work"
    bug, the call the frontend ALREADY makes is the *intended* endpoint,
    so a self-healing contract anchors on it (not the producer's route,
    which may be the bug). `endpoint()` is PRODUCER-only and must NOT be
    used for the consumer leg. No project / no rows -> [].
    """
    if not project_id:
        return []
    bound = _resolve_bound(limit, 500)
    out: list[dict[str, str]] = []
    with tenant_cursor(tenant_id) as cur:
        cur.execute(
            # `attrs_json::text LIKE` is type-agnostic (JSONB or TEXT
            # column) and pre-filters to the few files that make calls.
            """
            SELECT attrs_json
            FROM project_atlas
            WHERE tenant_id = %s AND workspace_id = %s AND project_id = %s
              AND kind = 'file' AND attrs_json::text LIKE '%%http_calls%%'
            ORDER BY file_path, id
            LIMIT %s
            """,
            (tenant_id, workspace_id, project_id, bound + 1),
        )
        rows = cur.fetchall() or []
    truncated = len(rows) > bound
    for r in rows[:bound]:
        attrs = (r.get("attrs_json") if isinstance(r, dict) else r[0])
        out.extend(_http_calls_from_attrs(attrs))
    return TruncatedList(out) if truncated else out


def producer_routes_for(
    tenant_id: str,
    *,
    workspace_id: str,
    project_id: str,
    limit: Optional[int] = None,
) -> list[dict]:
    """Every HTTP route a project's code SERVES, as
    {method, path, indexed_at}, read from `kind='endpoint'` atlas nodes
    (where extractors store the route as name='METHOD path', e.g.
    'GET /api/v1/courses/{id}'). Covers every language the extractors
    support (incl. C#/.NET, which is the common Squad backend).

    This is the PRODUCER side's source of truth for contract grounding:
    the route the backend already exposes is what the contract endpoint
    should be (server sovereignty). Distinct from `endpoint()`, which is
    a workspace-wide path-SUBSTRING lookup — this is a per-project
    enumerator and must be used for grounding. `indexed_at` rides along so
    the caller can apply a freshness gate. No project / no rows → [].
    """
    if not project_id:
        return []
    bound = _resolve_bound(limit, 500)
    out: list[dict] = []
    with tenant_cursor(tenant_id) as cur:
        cur.execute(
            """
            SELECT name, attrs_json, indexed_at
            FROM project_atlas
            WHERE tenant_id = %s AND workspace_id = %s AND project_id = %s
              AND kind = 'endpoint'
            ORDER BY name, file_path, id
            LIMIT %s
            """,
            (tenant_id, workspace_id, project_id, bound + 1),
        )
        rows = cur.fetchall() or []
    truncated = len(rows) > bound
    if truncated:
        rows = rows[:bound]
    for r in rows:
        name = (r.get("name") if isinstance(r, dict) else r[0]) or ""
        attrs = (r.get("attrs_json") if isinstance(r, dict) else r[1])
        idx_at = (r.get("indexed_at") if isinstance(r, dict) else r[2])
        method, path = "", ""
        # Canonical form: 'METHOD path' in `name`.
        parts = str(name).strip().split(None, 1)
        if len(parts) == 2 and parts[0].isalpha():
            method, path = parts[0].upper(), parts[1].strip()
        # Fall back to attrs for either half if the name wasn't canonical.
        if isinstance(attrs, str):
            try:
                import json as _json
                attrs = _json.loads(attrs)
            except Exception:
                attrs = None
        if isinstance(attrs, dict):
            # Supersession (Phase B): a route marked dead ([Obsolete] /
            # superseded) is RETIRED — exclude it from grounding evidence so
            # the resolver can't ground a new contract onto a dead route.
            if attrs.get("dead"):
                continue
            if not method:
                method = str(attrs.get("method") or "").upper()
            if not path:
                path = str(attrs.get("path") or attrs.get("route") or "").strip()
        if method and path:
            out.append({"method": method, "path": path, "indexed_at": idx_at})
    return TruncatedList(out) if truncated else out


def endpoint(
    tenant_id: str,
    *,
    workspace_id: str,
    path: str,
    method: Optional[str] = None,
) -> list[AtlasNode]:
    """Find endpoint handlers matching a URL path (and optionally method).

    The extractors store endpoint name as 'METHOD path' (e.g.
    'GET /reports/recorded-courses/{id}/learners'). When method is
    given, both `name` and `attrs.method` are checked for safety.

    Leading-slash normalization (2026-08-11 line audit): the C#/.NET
    extractor stores routes WITHOUT a leading slash ('GET api/x') while
    planner grounding queries the slashed form ('/api/x'). A substring
    ILIKE on '%/api/x%' then never matches 'GET api/x', so every existing
    .NET endpoint was reported "likely new — you are creating it"
    (anti-grounding → route invention). Stripping the query's leading
    slash makes the substring match BOTH stored forms.
    """
    norm_path = path.strip().lstrip("/") or path.strip()
    clauses = [
        "tenant_id = %s",
        "workspace_id = %s",
        "kind = 'endpoint'",
        "name ILIKE %s",
    ]
    args: list[Any] = [tenant_id, workspace_id, f"%{norm_path}%"]
    if method:
        clauses.append("(name ILIKE %s OR attrs_json->>'method' = %s)")
        args.append(f"{method.upper()} %")
        args.append(method.upper())

    with tenant_cursor(tenant_id) as cur:
        cur.execute(
            f"""
            SELECT {_NODE_COLS}
            FROM project_atlas
            WHERE {' AND '.join(clauses)}
            ORDER BY project_id, file_path
            """,
            tuple(args),
        )
        rows = cur.fetchall() or []
    return [_row_to_node(r) for r in rows]


def table(
    tenant_id: str,
    *,
    workspace_id: str,
    name: str,
) -> list[AtlasNode]:
    """Find every db_table node with this name across all projects in
    the workspace. Used by linker + cross-project queries:
    'who reads MAS_QUI_Attendance?' returns rows from B2B AND
    Backend v1 in one call."""
    with tenant_cursor(tenant_id) as cur:
        cur.execute(
            f"""
            SELECT {_NODE_COLS}
            FROM project_atlas
            WHERE tenant_id = %s
              AND workspace_id = %s
              AND kind = 'db_table'
              AND name = %s
            ORDER BY project_id
            """,
            (tenant_id, workspace_id, name),
        )
        rows = cur.fetchall() or []
        # 2026-06-25: case-insensitive fallback. Exact match runs first
        # (cheapest, preserves existing ordering/behaviour). Only when it
        # finds nothing do we retry case-insensitively — so a caller
        # querying 'payrequestoffers' still resolves 'PayRequestOffers'
        # instead of a phantom "table doesn't exist". SQL Server table
        # names are case-insensitive anyway, so two casings are the same
        # table; matching exact-first avoids surprising a caller that
        # genuinely wants the exact casing.
        if not rows:
            cur.execute(
                f"""
                SELECT {_NODE_COLS}
                FROM project_atlas
                WHERE tenant_id = %s
                  AND workspace_id = %s
                  AND kind = 'db_table'
                  AND lower(name) = lower(%s)
                ORDER BY project_id
                """,
                (tenant_id, workspace_id, name),
            )
            rows = cur.fetchall() or []
    return [_row_to_node(r) for r in rows]


def project_file_extensions(
    tenant_id: str,
    *,
    project_id: str,
    limit: int = 10,
) -> list[tuple[str, int]]:
    """Return [(extension, count), ...] sorted desc — derived from atlas
    nodes' file paths for one project. Used by spec_gen so it knows
    'this project is .cs not .py' even when discovery's grounded report
    isn't available (e.g. discovery failed and we're on the fallback).
    Returns [] if the project has no atlas nodes yet.
    """
    with tenant_cursor(tenant_id) as cur:
        cur.execute(
            """
            SELECT
                lower(substring(file_path FROM '\\.([A-Za-z0-9]+)$')) AS ext,
                count(*)::int AS n
            FROM project_atlas
            WHERE tenant_id = %s
              AND project_id = %s
              AND file_path ~ '\\.[A-Za-z0-9]+$'
            GROUP BY ext
            HAVING lower(substring(file_path FROM '\\.([A-Za-z0-9]+)$')) IS NOT NULL
            ORDER BY n DESC
            LIMIT %s
            """,
            (tenant_id, project_id, limit),
        )
        rows = cur.fetchall() or []
    out: list[tuple[str, int]] = []
    for r in rows:
        ext = r["ext"]
        n = r["n"]
        if ext:
            out.append((ext, n))
    return out


def project_summaries(
    tenant_id: str,
    *,
    project_ids: list[str],
) -> dict[str, dict[str, Any]]:
    """Return {project_id: {description, top_kinds}} for the given projects.

    `description` is the narrative written by the atlas indexer's
    summarizer (e.g. "lead qualification and funnel composition…").
    `top_kinds` is `[(kind, count), ...]` derived from the stored
    `attrs_json.source_counts` — the project's symbol-shape signature
    (e.g. `[("function", 1740), ("endpoint", 251), ("db_table", 47)]`).

    Used by spec_gen so the routing LLM sees what each project's code
    ACTUALLY contains, not just its human-given name. Projects without
    a project_summary atlas row are omitted from the result; callers
    treat absence as "no enrichment available" and fall through.
    """
    if not project_ids:
        return {}
    with tenant_cursor(tenant_id) as cur:
        cur.execute(
            """
            SELECT project_id, description, attrs_json
              FROM project_atlas
             WHERE tenant_id = %s
               AND kind = 'project_summary'
               AND project_id = ANY(%s)
            """,
            (tenant_id, list(project_ids)),
        )
        rows = cur.fetchall() or []
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        pid = r.get("project_id")
        if not pid:
            continue
        desc = (r.get("description") or "").strip()
        attrs = r.get("attrs_json") or {}
        counts = attrs.get("source_counts") if isinstance(attrs, dict) else {}
        if not isinstance(counts, dict):
            counts = {}
        top: list[tuple[str, int]] = sorted(
            ((str(k), int(v or 0)) for k, v in counts.items()),
            key=lambda kv: -kv[1],
        )[:6]
        out[pid] = {"description": desc[:400], "top_kinds": top}
    return out


def links_for(
    tenant_id: str,
    *,
    workspace_id: str,
    atlas_id: int,
    direction: str = "any",  # "src" | "dst" | "any"
) -> list[AtlasLink]:
    """All links touching `atlas_id`. `direction` filters which side."""
    if direction not in ("src", "dst", "any"):
        raise ValueError("atlas: direction must be 'src', 'dst', or 'any'")
    if direction == "src":
        where = "src_atlas_id = %s"
    elif direction == "dst":
        where = "dst_atlas_id = %s"
    else:
        where = "(src_atlas_id = %s OR dst_atlas_id = %s)"

    args: tuple
    if direction == "any":
        args = (tenant_id, workspace_id, atlas_id, atlas_id)
    else:
        args = (tenant_id, workspace_id, atlas_id)

    with tenant_cursor(tenant_id) as cur:
        cur.execute(
            f"""
            SELECT {_LINK_COLS}
            FROM project_atlas_links
            WHERE tenant_id = %s AND workspace_id = %s AND {where}
            ORDER BY confidence DESC, id
            """,
            args,
        )
        rows = cur.fetchall() or []
    return [_row_to_link(r) for r in rows]


def links_for_many(
    tenant_id: str,
    *,
    workspace_id: str,
    atlas_ids: list[int],
) -> list[AtlasLink]:
    """All links touching ANY id in `atlas_ids`, in ONE batch query.

    Returns every link whose src OR dst is in the set; the caller splits
    internal vs neighbor edges. Replaces the old per-node loop over an
    arbitrary `list(allowed_ids)[:16]` slice that routinely missed the
    link-bearing nodes. Empty input -> empty list.
    """
    ids = list({int(a) for a in atlas_ids})
    if not ids:
        return []
    with tenant_cursor(tenant_id) as cur:
        cur.execute(
            f"""
            SELECT {_LINK_COLS}
            FROM project_atlas_links
            WHERE tenant_id = %s AND workspace_id = %s
              AND (src_atlas_id = ANY(%s) OR dst_atlas_id = ANY(%s))
            ORDER BY confidence DESC, id
            """,
            (tenant_id, workspace_id, ids, ids),
        )
        rows = cur.fetchall() or []
    return [_row_to_link(r) for r in rows]
