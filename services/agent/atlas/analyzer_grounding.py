"""Atlas Analysis Brief — pre-grounding block for the analyzer stage.

Per project_atlas_architecture_doctrine (expert review 2026-05-24): the
analyzer must START from Atlas, then verify against source. Today the
analyzer gets Atlas only as optional tools, so it falls back to grep +
read_file loops — duplicate discovery, more tokens, missed cross-project
relationships.

This module produces an "Atlas Analysis Brief" — a compact, stage-
specific grounding block to inject into the analyzer's context BEFORE
it starts reasoning. It is best-effort: any DB blip returns an empty
string and the analyzer runs as before.

Format (intentionally tight — every line costs prompt tokens):

  ## ATLAS ANALYSIS BRIEF
  (todo + relevant symbols + known links + files to inspect first + risk hint)

The brief layers on top of the existing planner pre-grounding pattern:
- Reuses Levers A + B from `atlas.planner_grounding` (same code path,
  no duplication).
- Adds an analyzer-specific "known links" section so the analyzer sees
  the typed empirical edges (endpoint_writes_table, calls, etc.)
  Atlas already extracted — that's the cross-project intelligence the
  planner's lever A+B doesn't surface.
- Adds a "files to inspect first" section: a stable, ranked list the
  analyzer should read BEFORE any grep. Derived from the top symbols'
  file_paths, deduplicated.
- Adds a coarse risk hint based on link counts + node kinds touched
  (db_table + endpoint nodes => higher risk).

The block ends with the doctrine reminder:
  "Atlas is the map. Source is the truth. If atlas seems stale or
   wrong, report an ATLAS GAP rather than guessing."
"""
from __future__ import annotations

from typing import Any

from .db import links_for as _atlas_links_for
from .db import lookup as _atlas_lookup
from .db import semantic as _atlas_semantic
from .models import AtlasLink, AtlasNode
from .planner_grounding import (
    _extract_keywords,
    _lever_b_url_table_resolution,
)


def _format_link(
    link: AtlasLink,
    nodes_by_id: dict[int, AtlasNode],
) -> str:
    """One-line link render. Names beat numeric ids."""
    src = nodes_by_id.get(link.src_atlas_id)
    dst = nodes_by_id.get(link.dst_atlas_id)
    src_name = (getattr(src, "name", "") or f"#{link.src_atlas_id}") if src else f"#{link.src_atlas_id}"
    dst_name = (getattr(dst, "name", "") or f"#{link.dst_atlas_id}") if dst else f"#{link.dst_atlas_id}"
    conf = f" (conf {link.confidence:.2f})" if link.confidence is not None else ""
    return f"  {link.link_type}: {src_name} → {dst_name}{conf}"


def _risk_hint(
    nodes_by_kind: dict[str, list[AtlasNode]],
    link_count: int,
) -> str:
    """Coarse risk classification from observed shape — empirical
    only. Hard-fact inputs (kind counts, link count) — no LLM
    judgement. Customer-visible flows (endpoint + db_table) push
    risk up; isolated UI symbols leave it low.
    """
    has_endpoint = bool(nodes_by_kind.get("endpoint"))
    has_db_table = bool(nodes_by_kind.get("db_table"))
    n_total = sum(len(v) for v in nodes_by_kind.values())

    if has_endpoint and has_db_table:
        return "HIGH (touches both HTTP endpoint and database table — customer-facing data flow)"
    if has_endpoint or has_db_table:
        return "MEDIUM (touches " + ("endpoint" if has_endpoint else "database table") + " — verify shared callers)"
    if link_count >= 4 or n_total >= 12:
        return "MEDIUM (many connected symbols — verify blast radius)"
    return "LOW (isolated symbols, no DB/endpoint touched in atlas hits)"


def _files_to_inspect(
    nodes_by_kind: dict[str, list[AtlasNode]],
    *,
    limit: int = 8,
) -> list[str]:
    """Ranked, deduplicated list of files the analyzer should read
    FIRST. Order: endpoints → db_tables → classes → functions (most
    architecturally load-bearing first). Empty paths skipped.
    """
    out: list[str] = []
    seen: set[str] = set()
    for kind in ("endpoint", "db_table", "class", "function"):
        for n in nodes_by_kind.get(kind, []):
            fp = (getattr(n, "file_path", "") or "").strip()
            if not fp or fp in seen:
                continue
            seen.add(fp)
            out.append(fp)
            if len(out) >= limit:
                return out
    return out


def build_analyzer_atlas_brief(
    *,
    tenant_id: str,
    workspace_id: str,
    project_id: str,
    todo_description: str,
) -> str:
    """Compose the Atlas Analysis Brief for one analyzer invocation.

    Returns "" when every section came back empty — callers should
    append unconditionally; an empty string is a silent no-op.

    Safe to call with missing tenant_id / workspace_id — returns "".
    DB errors are logged + swallowed inside the lever helpers; this
    function adds its own outer try/except so a bad atlas state never
    breaks the analyzer.
    """
    if not (tenant_id and workspace_id and project_id):
        return ""
    if not (todo_description or "").strip():
        return ""

    try:
        keywords = _extract_keywords(todo_description, limit=6)
        # 2026-10-29: an all-Arabic todo has no Latin keywords — it is grounded by
        # the multilingual semantic search below instead of returning "".

        # Top symbols matching todo keywords (project-scoped). Same
        # selection logic as planner Lever A so the two stages agree
        # on what's relevant.
        seen_ids: set[Any] = set()
        nodes_by_kind: dict[str, list[AtlasNode]] = {}
        nodes_by_id: dict[int, AtlasNode] = {}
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
                nid = getattr(n, "id", None)
                if nid is None or nid in seen_ids:
                    continue
                seen_ids.add(nid)
                kind = getattr(n, "kind", "") or "?"
                nodes_by_kind.setdefault(kind, []).append(n)
                nodes_by_id[nid] = n
                if sum(len(v) for v in nodes_by_kind.values()) >= 20:
                    break
            if sum(len(v) for v in nodes_by_kind.values()) >= 20:
                break
        if sum(len(v) for v in nodes_by_kind.values()) < 8:
            for n in _atlas_semantic(tenant_id, workspace_id=workspace_id, query=todo_description,
                                     kinds=["endpoint", "db_table", "function", "class"],
                                     project_id=project_id, k=10):
                nid = getattr(n, "id", None)
                if nid is None or nid in seen_ids:
                    continue
                seen_ids.add(nid)
                nodes_by_kind.setdefault(getattr(n, "kind", "") or "?", []).append(n)
                nodes_by_id[nid] = n

        # Empirical link traversal — for each relevant node, pull the
        # typed edges Atlas already extracted. Capped at 12 to keep
        # the block compact.
        links: list[AtlasLink] = []
        link_seen: set[int] = set()
        for nid in list(nodes_by_id.keys())[:8]:
            try:
                for lk in _atlas_links_for(
                    tenant_id, workspace_id=workspace_id, atlas_id=nid,
                ):
                    if lk.id in link_seen:
                        continue
                    link_seen.add(lk.id)
                    links.append(lk)
                    if len(links) >= 12:
                        break
            except Exception:
                continue
            if len(links) >= 12:
                break

        # URL/table resolution — reuse planner lever B unchanged.
        url_table_block = _lever_b_url_table_resolution(
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            todo_description=todo_description,
        )

        # If we got nothing at all, return empty so caller appends
        # nothing — keeps the prompt tight.
        if not nodes_by_kind and not links and not url_table_block:
            return ""

        files_first = _files_to_inspect(nodes_by_kind)
        risk = _risk_hint(nodes_by_kind, len(links))

        lines: list[str] = [
            "## ATLAS ANALYSIS BRIEF",
            "Atlas is the map; source is the truth. Review this brief BEFORE any "
            "grep/list_dir/search_codebase call. Use read_file to verify atlas "
            "facts and inspect implementation detail. If atlas seems stale or "
            "wrong, report an ATLAS GAP in your output rather than guessing.",
            "",
            f"Keywords queried: {', '.join(keywords) or 'none (non-Latin todo) — semantic search'}",
            "",
        ]

        # Relevant symbols — bucketed by kind for the same reasons as
        # the planner block (model can scan one kind at a time).
        if nodes_by_kind:
            lines.append("### Relevant symbols (empirical — from extractor)")
            for kind in ("endpoint", "db_table", "class", "function"):
                bucket = nodes_by_kind.get(kind) or []
                if not bucket:
                    continue
                lines.append(f"\n**{kind}** ({len(bucket)})")
                for n in bucket:
                    sig = (getattr(n, "signature", "") or "").strip()
                    sig_trim = (sig[:100] + "…") if len(sig) > 100 else sig
                    fp = getattr(n, "file_path", "") or ""
                    ln = getattr(n, "line_start", None)
                    ln_s = f":{ln}" if ln else ""
                    name = getattr(n, "name", "") or ""
                    extra = f"  {sig_trim}" if sig_trim else ""
                    lines.append(f"  - `{name}` → `{fp}{ln_s}`{extra}")
            lines.append("")

        # Known links — the cross-project graph the analyzer would
        # otherwise miss entirely. Empirical, confidence-scored.
        if links:
            lines.append("### Known links (empirical — from linker)")
            for lk in links:
                lines.append(_format_link(lk, nodes_by_id))
            lines.append("")

        # URL + table resolution — planner Lever B, reused as-is.
        # Already includes its own H2 header; just append.
        if url_table_block:
            lines.append(url_table_block)
            lines.append("")

        # Files to inspect first — ranked, deduplicated.
        if files_first:
            lines.append("### Files to inspect first (in priority order)")
            for fp in files_first:
                lines.append(f"  - `{fp}`")
            lines.append("")

        # Risk hint — coarse, empirical.
        lines.append(f"### Risk hint: {risk}")
        lines.append("")
        lines.append(
            "**Rule:** start from this brief; verify with read_file; "
            "do not grep before reading the listed files. Report ATLAS "
            "GAP if a relevant symbol is missing."
        )

        from observability import brain_metrics as _bm  # noqa: PLC0415
        _bm.hit("atlas", "inject", tenant_id=tenant_id, stage="analyzer")
        return "\n".join(lines) + "\n"
    except Exception as exc:  # noqa: BLE001
        # Never let an atlas error break the analyzer. Silent failure
        # is the documented contract — caller appends "" and the
        # analyzer runs as today.
        print(
            f"[atlas.analyzer_brief] non-fatal failure: "
            f"{type(exc).__name__}: {str(exc)[:160]}",
            flush=True,
        )
        return ""
