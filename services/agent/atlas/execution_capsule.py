"""Atlas Execution Capsule — scope-constrained instruction packet for
the executor stage.

Per project_atlas_architecture_doctrine (expert review 2026-05-24):
the executor must NOT freely browse Atlas and edit anything. It needs
discipline. Give it a capsule, not unlimited curiosity.

Capsule shape:

  {
    "allowed_edit_files":               [...],   # planner-approved scope
    "read_first":                       [...],   # files to read before editing
    "do_not_touch_without_scope_expansion": [...], # high-risk siblings
    "atlas_facts":                      [...],   # typed empirical links
    "verification_targets":             [...],   # from acceptance_check
  }

Derivation rules (all empirical, no LLM judgement):

  allowed_edit_files
    = the planner's expected_files list. This is already the post-flight
      plan-completion gate's allow-list (claude_runner._diff_plan_vs_actual).

  read_first
    = atlas neighbors of allowed_edit_files, by typed link traversal:
      • file containing a node that imports / calls / is-called-by a node
        in an allowed file
      • file containing a db_table that an allowed endpoint reads/writes
      • file containing a route that points at an allowed endpoint
      capped at 10, deduplicated, excluding any path already in allowed.

  do_not_touch_without_scope_expansion
    = the high-risk-sibling set. Two sources:
      • atlas nodes whose file_path matches a hardcoded high-risk pattern
        (auth, payment, billing, migration, secret) and shares any link
        with allowed nodes (i.e. the bug analogy: "fixing certs
        accidentally touches AuthController"),
      • atlas nodes that share a db_table with allowed nodes when the
        sibling lives in a different project (cross-tenant risk).
      capped at 10.

  atlas_facts
    = the typed links between allowed nodes, with confidence. Surfaces
      the structural reality the executor should respect (e.g. "this
      endpoint writes that table") without making the executor traverse
      the graph itself.

  verification_targets
    = bullet-extracted from acceptance_check. Customer-facing language;
      the executor uses it to know what "done" looks like.

The capsule is rendered into the executor prompt as a structured block
the executor must obey. Scope expansion requires a `SCOPE EXPANSION
REQUEST:` block in the executor's output, with file path + reason +
atlas evidence + risk — enforced by the executor prompt rules in
claude_runner.

Best-effort: any atlas failure returns an empty/minimal capsule
preserving allowed_edit_files (the only field claude_runner already
respects via expected_files). Never raises.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .db import links_for_many as _atlas_links_for_many
from .db import nodes_in_files as _atlas_nodes_in_files

# Filename substrings that indicate high-risk siblings. Case-insensitive
# match on file_path. Empirical — auth/payment/migration/secret/config
# changes have always been the highest-blast-radius edits.
_HIGH_RISK_FILENAME_PATTERNS = (
    "auth", "payment", "billing", "migration", "migrations",
    "secret", ".env", "config/prod", "configuration/prod",
    "permission", "tenant",
)


@dataclass(slots=True)
class ExecutionCapsule:
    allowed_edit_files: list[str] = field(default_factory=list)
    read_first: list[str] = field(default_factory=list)
    do_not_touch_without_scope_expansion: list[str] = field(default_factory=list)
    atlas_facts: list[dict[str, Any]] = field(default_factory=list)
    verification_targets: list[str] = field(default_factory=list)

    def is_empty(self) -> bool:
        return not (
            self.allowed_edit_files
            or self.read_first
            or self.do_not_touch_without_scope_expansion
            or self.atlas_facts
            or self.verification_targets
        )


_BULLET_RE = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+(.+?)\s*$", re.MULTILINE)


def _parse_verification_targets(acceptance_check: str) -> list[str]:
    """Extract bullets from acceptance_check prose. If no bullets are
    found, fall back to splitting on newlines (capped). Customer-
    facing language is preserved verbatim — no LLM re-write."""
    if not (acceptance_check or "").strip():
        return []
    bullets = [m.group(1).strip() for m in _BULLET_RE.finditer(acceptance_check)]
    if bullets:
        return [b for b in bullets[:8] if b]
    # Fallback: split on blank lines, take first 4 non-empty.
    chunks = [c.strip() for c in re.split(r"\n\s*\n", acceptance_check) if c.strip()]
    return chunks[:4]


def _is_high_risk_path(file_path: str) -> bool:
    fp_lower = (file_path or "").lower()
    return any(pat in fp_lower for pat in _HIGH_RISK_FILENAME_PATTERNS)


def build_execution_capsule(
    *,
    tenant_id: str,
    workspace_id: str,
    project_id: str,
    allowed_edit_files: list[str],
    acceptance_check: str = "",
) -> ExecutionCapsule:
    """Build the capsule for one executor invocation.

    Best-effort. Atlas DB errors are caught + a partial capsule is
    returned (allowed_edit_files preserved, atlas-derived sections
    empty). Caller should always pass allowed_edit_files even if
    atlas fails — that's the load-bearing field downstream.
    """
    capsule = ExecutionCapsule(
        allowed_edit_files=list(allowed_edit_files or []),
        verification_targets=_parse_verification_targets(acceptance_check),
    )

    if not capsule.allowed_edit_files:
        # Nothing to constrain; verification targets only.
        return capsule

    if not (tenant_id and workspace_id):
        return capsule

    try:
        # Resolve allowed files to atlas nodes (project-scoped).
        allowed_nodes = _atlas_nodes_in_files(
            tenant_id,
            workspace_id=workspace_id,
            file_paths=capsule.allowed_edit_files,
            project_id=project_id or None,
            # Generous cap: one large file (e.g. an EF DataContext with 400+
            # nodes) must not flood out the OTHER allowed files' nodes — they
            # carry the endpoints/functions that actually own the links.
            limit=2000,
        )
    except Exception as exc:  # noqa: BLE001
        print(
            f"[atlas.execution_capsule] nodes_in_files failed: "
            f"{type(exc).__name__}: {str(exc)[:160]}",
            flush=True,
        )
        return capsule

    if not allowed_nodes:
        # No atlas hits for the allow-list — file is too new to be
        # indexed, or planner emitted speculative paths. Capsule stays
        # constrained to allowed + verification only.
        return capsule

    allowed_ids = {n.id for n in allowed_nodes}
    allowed_files_set = {n.file_path for n in allowed_nodes if n.file_path}

    # Traverse links — collect neighbor node ids + the link itself for
    # atlas_facts.
    neighbor_ids: set[int] = set()
    internal_links: list[Any] = []  # links where both ends are allowed
    try:
        # ONE batch query over ALL allowed nodes. (Was: a per-node loop over
        # `list(allowed_ids)[:16]` — an arbitrary, hash-ordered 16-id slice of
        # an unordered SET, which routinely missed the link-bearing nodes and
        # falsely reported an empty graph. See db.links_for_many.)
        for lk in _atlas_links_for_many(
            tenant_id, workspace_id=workspace_id, atlas_ids=list(allowed_ids),
        ):
            src_in = lk.src_atlas_id in allowed_ids
            dst_in = lk.dst_atlas_id in allowed_ids
            if src_in and dst_in:
                internal_links.append(lk)
            else:
                neighbor_ids.add(lk.dst_atlas_id if src_in else lk.src_atlas_id)
                if len(neighbor_ids) >= 60:
                    break
    except Exception as exc:  # noqa: BLE001
        print(
            f"[atlas.execution_capsule] links_for_many failed: "
            f"{type(exc).__name__}: {str(exc)[:160]}",
            flush=True,
        )
        # Fall through — neighbor_ids may be partial.

    # Resolve neighbor ids to nodes via a second nodes_in_files pass
    # (over their file_paths). Skipped if neighbor lookup fails.
    neighbor_nodes: list[Any] = []
    if neighbor_ids:
        try:
            # Direct by-id resolution (2026-10-22): the old
            # lookup(project, limit=500) slice dropped every neighbour
            # outside an arbitrary 500 of the project's nodes.
            from .db import nodes_by_ids as _atlas_nodes_by_ids
            id_to_node = {n.id: n for n in _atlas_nodes_by_ids(
                tenant_id, workspace_id=workspace_id, ids=neighbor_ids)}
            neighbor_nodes = [
                id_to_node[nid] for nid in neighbor_ids if nid in id_to_node
            ]
        except Exception:
            neighbor_nodes = []

    # ── read_first ────────────────────────────────────────────────
    # Neighbor files (excluding allowed). Ranked by kind (endpoint /
    # db_table first as they're load-bearing).
    read_first_paths: list[str] = []
    seen_rf: set[str] = set(allowed_files_set)
    for kind in ("endpoint", "db_table", "class", "function"):
        for n in neighbor_nodes:
            if getattr(n, "kind", "") != kind:
                continue
            fp = (getattr(n, "file_path", "") or "").strip()
            if not fp or fp in seen_rf:
                continue
            seen_rf.add(fp)
            read_first_paths.append(fp)
            if len(read_first_paths) >= 10:
                break
        if len(read_first_paths) >= 10:
            break
    capsule.read_first = read_first_paths

    # ── do_not_touch_without_scope_expansion ──────────────────────
    # Two sources:
    #   1. neighbor files matching a high-risk filename pattern
    #   2. neighbor files in a DIFFERENT project (cross-project risk)
    forbidden: list[str] = []
    seen_f: set[str] = set(allowed_files_set) | set(read_first_paths)
    for n in neighbor_nodes:
        fp = (getattr(n, "file_path", "") or "").strip()
        if not fp or fp in seen_f:
            continue
        is_risky = _is_high_risk_path(fp)
        is_cross_project = (
            project_id
            and getattr(n, "project_id", "") != project_id
        )
        if is_risky or is_cross_project:
            seen_f.add(fp)
            forbidden.append(fp)
            if len(forbidden) >= 10:
                break
    capsule.do_not_touch_without_scope_expansion = forbidden

    # ── atlas_facts ───────────────────────────────────────────────
    # Internal links between allowed nodes. Use names + confidence;
    # numeric atlas_ids are noise in an LLM prompt.
    id_to_name = {n.id: getattr(n, "name", "") or f"#{n.id}" for n in allowed_nodes}
    for n in neighbor_nodes:
        nid = getattr(n, "id", None)
        if nid is not None:
            id_to_name[nid] = getattr(n, "name", "") or f"#{nid}"
    facts: list[dict[str, Any]] = []
    fact_seen: set[tuple] = set()
    for lk in internal_links:
        key = (lk.link_type, lk.src_atlas_id, lk.dst_atlas_id)
        if key in fact_seen:
            continue
        fact_seen.add(key)
        facts.append({
            "type":       lk.link_type,
            "from":       id_to_name.get(lk.src_atlas_id, f"#{lk.src_atlas_id}"),
            "to":         id_to_name.get(lk.dst_atlas_id, f"#{lk.dst_atlas_id}"),
            "confidence": round(float(lk.confidence or 0.0), 2),
        })
        if len(facts) >= 12:
            break
    capsule.atlas_facts = facts

    from observability import brain_metrics as _bm  # noqa: PLC0415
    _bm.hit("atlas", "inject" if (facts or capsule.read_first) else "miss", tenant_id=tenant_id,
            ok=bool(facts or capsule.read_first), stage="executor")
    return capsule


def render_execution_capsule(capsule: ExecutionCapsule) -> str:
    """Render the capsule into a markdown block suitable for the
    executor's task prompt. Empty capsule renders as "" (caller skips
    injection).
    """
    if capsule.is_empty():
        return ""

    lines: list[str] = [
        "## EXECUTION CAPSULE (Atlas-grounded scope — HARD RULE)",
        "Atlas is the map; source is the truth. Edit only files in "
        "`allowed_edit_files`. Read files in `read_first` BEFORE editing. "
        "Files in `do_not_touch_without_scope_expansion` require a "
        "structured scope-expansion request — do NOT edit them silently.",
        "",
    ]

    if capsule.allowed_edit_files:
        lines.append("### allowed_edit_files (you may write these)")
        for fp in capsule.allowed_edit_files:
            lines.append(f"  - `{fp}`")
        lines.append("")

    if capsule.read_first:
        lines.append(
            "### read_first (atlas neighbors — read BEFORE editing to "
            "understand the contract you're touching)"
        )
        for fp in capsule.read_first:
            lines.append(f"  - `{fp}`")
        lines.append("")

    if capsule.do_not_touch_without_scope_expansion:
        lines.append(
            "### do_not_touch_without_scope_expansion (high-risk siblings — "
            "auth/payment/migration/cross-project; edit ONLY via scope "
            "expansion request below)"
        )
        for fp in capsule.do_not_touch_without_scope_expansion:
            lines.append(f"  - `{fp}`")
        lines.append("")

    if capsule.atlas_facts:
        lines.append("### atlas_facts (typed empirical links between your allowed files)")
        for f in capsule.atlas_facts:
            lines.append(
                f"  - {f['type']}: {f['from']} → {f['to']}  "
                f"(conf {f['confidence']})"
            )
        lines.append("")

    if capsule.verification_targets:
        lines.append("### verification_targets (what 'done' looks like — verbatim from acceptance check)")
        for v in capsule.verification_targets:
            lines.append(f"  - {v}")
        lines.append("")

    lines.extend([
        "### Scope expansion request format",
        "If you need to edit a file outside `allowed_edit_files`, emit a "
        "block in your output BEFORE making the edit:",
        "",
        "```",
        "SCOPE EXPANSION REQUEST",
        "requested_file: <path>",
        "reason: <why this file must be edited>",
        "atlas_evidence: <link type + symbols that justify it>",
        "risk: low|medium|high",
        "```",
        "",
        "Then proceed only if the scope is genuinely required to ship the "
        "todo. Do not invent expansions to silence the rule.",
    ])
    return "\n".join(lines) + "\n"
