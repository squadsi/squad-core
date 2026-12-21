"""Atlas-derived pre-grounding for the planner.

Why: the planner's tool-call loop costs scale with the number of
rounds spent discovering code via `search_codebase` + `read_file`.
Atlas already knows what symbols + endpoints + tables exist in the
project. If we feed those to the planner UP FRONT, the model can
read_file directly instead of grep-discovering. Live evidence
(2026-05-19 spec_5acedb905edc4e07): 18-20 planning rounds per todo,
input growing 8K → 32K tokens — most of that growth is tool-result
appendage from search_codebase fanout.

Three levers, all best-effort (atlas DB blip → empty block,
planner runs as today):

  A. Pre-grounding: top symbols matching todo keywords + a slice of
     the project's overall shape (endpoints + db_tables).
  B. URL / table resolution: anything the todo description names
     resolved to its handler/owner via atlas.endpoint / atlas.table.
  C. Globs resolution: spec_generator's `touches_files_glob` hint
     turned into the actual files that exist (so the planner sees
     what's new vs what already exists).

The output is a string ready to append to `planner_context`. Every
section is omitted when atlas returns nothing for it — no empty
placeholders.
"""
from __future__ import annotations

import re
from typing import Any

from .db import endpoint as _atlas_endpoint
from .db import lookup as _atlas_lookup
from .db import semantic as _atlas_semantic
from .db import table as _atlas_table
from .models import AtlasNode

# Path-only regex — same shape as spec_generator._PATH_RE. Matches
# bare /api/..., /admin/..., /v1/..., etc. Conservative on purpose:
# the goal is to avoid false-positive grabbing of prose containing
# slashes. Tests live in tests/test_atlas_planner_grounding.py.
_PATH_RE = re.compile(
    r"(?:(?<=\s)|(?<=^)|(?<=[`'\"(]))"
    r"(/(?:api|admin|v\d+|graphql|rest|public|internal)"
    r"/[A-Za-z0-9_\-./{}:]+)",
)

# Token that looks like a database table or class name — TitleCase
# words 4+ chars long. Arabic/Turkish text in the message is
# ignored (table names + class names live in code, which is English).
_TABLE_NAME_RE = re.compile(r"\b([A-Z][A-Za-z]{3,}(?:_[A-Z][A-Za-z]+)*)\b")

# Stop-words that would match too many atlas nodes — drop them from
# keyword extraction.
_STOP_WORDS = frozenset({
    "the", "and", "for", "with", "this", "that", "from", "into",
    "page", "form", "data", "user", "users", "list", "show",
    "create", "add", "new", "make", "build", "add", "endpoint",
    "step", "module", "value", "field", "input", "submit",
})


def _extract_keywords(text: str, *, limit: int = 6) -> list[str]:
    """Pull candidate keywords from a todo description.

    Lowercases, splits on non-word chars, drops stop-words + tokens
    shorter than 4 chars. Preserves first-occurrence order. Used for
    seeding atlas.lookup(name=keyword) — atlas matches ILIKE %name%,
    so we want specific tokens like "funnel", "score", "rate",
    "leadinput", not "create" / "page" / "form".
    """
    if not text:
        return []
    seen: set[str] = set()
    out: list[str] = []
    # Strip Arabic + non-Latin so we don't issue ILIKE on diacritics.
    cleaned = re.sub(r"[^\x00-\x7F]+", " ", text)
    for tok in re.split(r"[^A-Za-z0-9_]+", cleaned.lower()):
        if len(tok) < 4:
            continue
        if tok in _STOP_WORDS:
            continue
        if tok in seen:
            continue
        seen.add(tok)
        out.append(tok)
        if len(out) >= limit:
            break
    return out


def _format_node(n: AtlasNode) -> str:
    """One-line node render. Keep tight — every line costs a token
    on the planner's prompt budget. Signature is the most useful
    field after file_path; truncate to keep the line readable."""
    sig = (getattr(n, "signature", "") or "").strip()
    sig_trim = (sig[:120] + "…") if len(sig) > 120 else sig
    fp = getattr(n, "file_path", "") or ""
    ln_s = getattr(n, "line_start", None)
    ln = f":{ln_s}" if ln_s else ""
    name = getattr(n, "name", "") or ""
    if sig_trim:
        return f"  {name}  →  {fp}{ln}  {sig_trim}"
    return f"  {name}  →  {fp}{ln}"


def _lever_a_pregrounding(
    *,
    tenant_id: str,
    workspace_id: str,
    project_id: str,
    todo_description: str,
) -> str:
    """Lever A — pull top atlas hits matching the todo's keywords.

    Strategy:
      • Extract up to 6 keywords from the todo description.
      • For each keyword, lookup symbols across (endpoint, db_table,
        function, class) limited to this project.
      • Cap total at 25 nodes after dedup so the block stays small.

    Returns the rendered text block, or "" if nothing matched."""
    if not (tenant_id and workspace_id and project_id):
        return ""
    keywords = _extract_keywords(todo_description, limit=6)
    # 2026-10-29: NO early return on zero keywords. The extractor keeps only Latin
    # tokens, so an all-Arabic todo («خدمة تقرير محتويات الدورة …», S-ZVYKX1 /
    # S-KX8JBZ) used to get NO atlas grounding at all — the multilingual semantic
    # search below never ran. It is the Arabic path now.
    if not (todo_description or "").strip():
        return ""
    seen_ids: set[Any] = set()
    nodes_by_kind: dict[str, list[AtlasNode]] = {}
    for kw in keywords:
        try:
            hits = _atlas_lookup(
                tenant_id,
                workspace_id=workspace_id,
                name=kw,
                kinds=["endpoint", "db_table", "function", "class"],
                project_id=project_id,
                limit=10,
            )
        except Exception:
            continue
        for n in hits:
            nid = getattr(n, "id", None) or getattr(n, "atlas_id", None) \
                or (getattr(n, "name", ""), getattr(n, "file_path", ""),
                    getattr(n, "line_start", 0))
            if nid in seen_ids:
                continue
            seen_ids.add(nid)
            kind = getattr(n, "kind", "") or "?"
            nodes_by_kind.setdefault(kind, []).append(n)
            if sum(len(v) for v in nodes_by_kind.values()) >= 25:
                break
        if sum(len(v) for v in nodes_by_kind.values()) >= 25:
            break

    # ── Cosine top-k merge (2026-08-11 line audit, Subsystem 2 #5) ──────────
    # Keyword ILIKE + recency alone silently misses entities whose atlas NAME
    # differs from the todo's wording. Merge meaning-ranked semantic hits so a
    # todo like "stop the report showing yesterday's date" still grounds the
    # completion-date handler even though "yesterday" matches no symbol name.
    # Fail-open: semantic() returns [] when embeddings are unavailable, so this
    # can only ADD recall, never regress the keyword path.
    if sum(len(v) for v in nodes_by_kind.values()) < 25:
        # semantic() is fail-open (returns [] on any embedding/DB error), so no
        # guard needed here — it can only ADD recall.
        sem_hits = _atlas_semantic(
            tenant_id,
            workspace_id=workspace_id,
            query=todo_description,
            kinds=["endpoint", "db_table", "function", "class"],
            project_id=project_id,
            k=12,
        )
        for n in sem_hits:
            nid = getattr(n, "id", None) or getattr(n, "atlas_id", None) \
                or (getattr(n, "name", ""), getattr(n, "file_path", ""),
                    getattr(n, "line_start", 0))
            if nid in seen_ids:
                continue
            seen_ids.add(nid)
            kind = getattr(n, "kind", "") or "?"
            nodes_by_kind.setdefault(kind, []).append(n)
            if sum(len(v) for v in nodes_by_kind.values()) >= 25:
                break

    if not nodes_by_kind:
        # Mandatory FOUND-NOTHING block (2026-08-11 audit): a silent "" reads to
        # the planner as "no grounding needed" and it invents paths — the #1
        # empty-plan root ("grounding fails silently"). Say it explicitly.
        return (
            "## ATLAS PRE-GROUNDING — NO INDEXED SYMBOLS MATCHED THIS TODO\n"
            f"(keyword + semantic search both returned nothing for: "
            f"{', '.join(keywords) or 'the (non-Latin) todo text'})\n\n"
            "This does NOT mean the code is absent. Either this todo touches "
            "genuinely new code, OR the atlas is stale / this project isn't "
            "fully indexed. Do NOT assume any file path, route, table, or symbol "
            "exists — VERIFY each with read_file / search_codebase before you "
            "name it in the plan. If a required entity cannot be grounded, emit "
            "BLOCKED naming the specific missing entity rather than inventing it."
        )

    lines = [
        "## ATLAS PRE-GROUNDING — indexed symbols matching this todo",
        f"(keyword + semantic search; keywords: {', '.join(keywords) or 'none (non-Latin todo) — semantic only'})",
        "",
        "Trust this list — these symbols ARE in the codebase. Use "
        "read_file on the cited paths directly instead of search_codebase.",
        "",
    ]
    for kind in ("endpoint", "db_table", "class", "function"):
        bucket = nodes_by_kind.get(kind) or []
        if not bucket:
            continue
        lines.append(f"### {kind} ({len(bucket)})")
        for n in bucket:
            lines.append(_format_node(n))
        lines.append("")
    return "\n".join(lines)


def _lever_b_url_table_resolution(
    *,
    tenant_id: str,
    workspace_id: str,
    todo_description: str,
) -> str:
    """Lever B — for every URL path / table-looking token in the
    todo description, resolve via atlas.endpoint / atlas.table.

    Tells the planner what's NEW (zero atlas hits) vs what EXISTS
    (resolved to specific files). The model wastes rounds re-
    discovering this otherwise.
    """
    if not (tenant_id and workspace_id and todo_description):
        return ""

    # Extract bare URL paths.
    paths: list[str] = []
    for m in _PATH_RE.finditer(todo_description):
        p = m.group(1).rstrip(".,;:!?)\"'`")
        if p and p not in paths:
            paths.append(p)
        if len(paths) >= 6:
            break

    # Extract candidate table names. TitleCase tokens.
    tables: list[str] = []
    for m in _TABLE_NAME_RE.finditer(todo_description):
        t = m.group(1)
        if t.lower() in _STOP_WORDS:
            continue
        if t not in tables:
            tables.append(t)
        if len(tables) >= 6:
            break

    if not paths and not tables:
        return ""

    sections: list[str] = []
    if paths:
        path_lines: list[str] = []
        for p in paths:
            try:
                hits = _atlas_endpoint(
                    tenant_id, workspace_id=workspace_id, path=p,
                )
            except Exception:
                hits = []
            if not hits:
                path_lines.append(f"  `{p}` — NOT INDEXED (likely new — you are creating it).")
                continue
            owners = sorted({getattr(n, "project_id", "") for n in hits if getattr(n, "project_id", "")})
            owners_str = ", ".join(owners) or "?"
            sample = hits[0]
            fp = getattr(sample, "file_path", "") or ""
            ln = getattr(sample, "line_start", None) or 0
            path_lines.append(
                f"  `{p}` — handler in {owners_str}  →  {fp}:{ln}" + _data_access_suffix(sample)
            )
        if path_lines:
            sections.append("### URL paths mentioned")
            sections.extend(path_lines)
            sections.append("")

    if tables:
        tbl_lines: list[str] = []
        for t in tables:
            try:
                hits = _atlas_table(tenant_id, workspace_id=workspace_id, name=t)
            except Exception:
                hits = []
            if not hits:
                continue  # noise candidate, skip
            owners = sorted({getattr(n, "project_id", "") for n in hits if getattr(n, "project_id", "")})
            owners_str = ", ".join(owners) or "?"
            sample = hits[0]
            fp = getattr(sample, "file_path", "") or ""
            tbl_lines.append(
                f"  `{t}` — db_table defined in {owners_str}  →  {fp}"
            )
        if tbl_lines:
            sections.append("### Tables/classes mentioned")
            sections.extend(tbl_lines)
            sections.append("")

    if not sections:
        return ""
    return "## ATLAS URL + TABLE RESOLUTION\n\n" + "\n".join(sections)


def _data_access_suffix(node) -> str:
    """'; reads X, Y; writes Z' from the endpoint's attrs.data_access (atlas.links)."""
    da = (getattr(node, "attrs", None) or {}).get("data_access")
    if not isinstance(da, dict) or da.get("status") != "resolved":
        return ""
    tabs = [t for t in (da.get("tables") or []) if isinstance(t, dict)]
    reads = sorted({t.get("table") for t in tabs if t.get("op") == "read" and t.get("table")})[:6]
    writes = sorted({t.get("table") for t in tabs if t.get("op") == "write" and t.get("table")})[:6]
    parts = []
    if reads:
        parts.append("reads " + ", ".join(reads))
    if writes:
        parts.append("writes " + ", ".join(writes))
    return ("; " + "; ".join(parts)) if parts else ""


def _lever_c_globs_resolution(
    *,
    tenant_id: str,
    workspace_id: str,
    project_id: str,
    touches_globs: list[str],
) -> str:
    """Lever C — for each `touches_files_glob` the spec generator
    emitted, check atlas for files that already exist matching it.
    Tells the planner which files in the predicted-scope are new vs
    existing.

    The atlas index doesn't support glob expansion natively, so we
    convert each glob into a SQL LIKE pattern. Globs are bounded to
    8 for prompt-budget reasons; anything past that is dropped.
    """
    if not (tenant_id and workspace_id and project_id and touches_globs):
        return ""
    import fnmatch

    # Pull every file_path from atlas for this project, once. With
    # the workspace_id + project_id filters, this is bounded —
    # `project_atlas` is one row per indexed symbol so a
    # function-heavy project might have 1-2K paths. Cheap to scan
    # client-side once.
    paths_in_project: set[str] = set()
    try:
        # Use lookup with no name filter to pull all project nodes,
        # bounded at a sane upper limit. We only need distinct paths.
        # (atlas.db doesn't expose a "list_files" helper; this is
        # the cheapest path without a new DB query.)
        from .db import project_file_paths as _atlas_paths  # noqa: PLC0415
        paths_in_project.update(_atlas_paths(
            tenant_id, workspace_id=workspace_id, project_id=project_id))
    except Exception:
        return ""

    if not paths_in_project:
        return ""

    lines: list[str] = []
    for glob in (touches_globs or [])[:8]:
        if not isinstance(glob, str) or not glob.strip():
            continue
        matched = sorted(p for p in paths_in_project if fnmatch.fnmatch(p, glob))
        if matched:
            lines.append(f"  `{glob}`  →  EXISTS:")
            for fp in matched[:6]:
                lines.append(f"      {fp}")
            if len(matched) > 6:
                lines.append(f"      … +{len(matched) - 6} more")
        else:
            lines.append(f"  `{glob}`  →  no matches (will be CREATED).")

    if not lines:
        return ""
    return (
        "## ATLAS — expected touched files (from spec_generator's "
        "touches_files_glob)\n\n" + "\n".join(lines)
    )


def build_planner_atlas_block(
    *,
    tenant_id: str,
    workspace_id: str,
    project_id: str,
    todo_description: str,
    touches_globs: list[str] | None = None,
) -> str:
    """Compose Lever A + B + C into one block ready to append to
    `planner_context`. Returns "" when every lever came back empty —
    callers should append unconditionally, an empty string is a
    silent no-op.
    """
    parts: list[str] = []
    a = _lever_a_pregrounding(
        tenant_id=tenant_id, workspace_id=workspace_id,
        project_id=project_id, todo_description=todo_description,
    )
    if a:
        parts.append(a)

    b = _lever_b_url_table_resolution(
        tenant_id=tenant_id, workspace_id=workspace_id,
        todo_description=todo_description,
    )
    if b:
        parts.append(b)

    c = _lever_c_globs_resolution(
        tenant_id=tenant_id, workspace_id=workspace_id,
        project_id=project_id, touches_globs=(touches_globs or []),
    )
    if c:
        parts.append(c)

    from observability import brain_metrics as _bm  # noqa: PLC0415
    _bm.hit("atlas", "inject" if parts else "miss", tenant_id=tenant_id, ok=bool(parts), stage="planner")
    if not parts:
        return ""
    return "\n\n".join(parts) + "\n"
