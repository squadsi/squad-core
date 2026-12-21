"""atlas/glossary.py — business-term ↔ code mapping.

Phase 5C (2026-05-14). Closes the gap between customer-domain language
and code symbols. When a customer asks Squad to "fix the renewal
flow" or "the abandoned cart job is broken", the agent should map
those terms directly to atlas nodes — not waste 3-5 LLM rounds
greping.

Architecture:

  business_term node      = one customer-domain concept (e.g. "renewal",
                            "lead score", "abandoned cart"). Has its
                            own description_embedding so atlas_search
                            can match against IT, not just code.
  mentions link           = business_term → atlas node (function /
                            class / endpoint / db_table) that
                            implements the term. Bidirectional via
                            atlas_links lookup.

Sources of candidate terms:
  • README / project descriptions (the customer's own docs)
  • Past spec descriptions for the same workspace
  • Manually-added via admin endpoint (operator-curated)

Cost (per AWS pricing):
  • Term extraction: 1 Haiku call per source doc (~$0.002 each)
  • Term embedding: $0 (free at this scale)
  • Term→code matching: 1 vector search per term, in-DB, free
  • Bootstrap for a typical 5-project workspace: ~$1-2 in LLM, one-time
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Optional

_log = logging.getLogger(__name__)


# ── Term-extraction prompt ────────────────────────────────────────────────


_EXTRACT_SYSTEM = (
    "You extract BUSINESS DOMAIN TERMS from product/code descriptions. "
    "These are nouns or short noun phrases that a non-technical customer "
    "would use when describing what their software does or asking for "
    "fixes — not code-level identifiers.\n\n"
    "Examples of GOOD terms: \"customer renewal\", \"lead score\", "
    "\"abandoned cart\", \"course enrollment\", \"refund flow\", \"opt-in\".\n"
    "Examples of BAD terms (skip): \"function\", \"class\", \"endpoint\", "
    "\"UserController\", \"GetUserById\", any quoted code identifiers, "
    "library names (\"React\", \"Postgres\"), HTTP verbs.\n\n"
    "Return ONLY JSON: {\"terms\": [{\"term\": \"...\", \"hint\": \"one-sentence "
    "definition based on the source\"}, ...]}. No markdown, no preamble.\n"
    "Cap at 25 terms per call. Skip duplicates."
)


def extract_terms(
    source_text: str,
    source_label: str = "<unknown>",
    *,
    tenant_id: Optional[str] = None,
    project_id: Optional[str] = None,
) -> list[dict[str, str]]:
    """Extract business-domain `{term, hint}` dicts from `source_text`.

    Model selection: driven by `stage_model_config` row `atlas_glossary`
    (seeded by migration 048). Primary Nova Lite; falls back to
    Haiku 4.5 / Sonnet 4.6. Cost is metered + tagged inside
    `invoke_text`.

    Returns [] on empty input or extraction failure.
    """
    if not source_text or len(source_text.strip()) < 40:
        return []

    user_text = (
        f"Source: {source_label}\n\n"
        f"---\n{source_text[:12000]}\n---\n\n"
        f"Extract business-domain terms."
    )

    from atlas.llm_client import invoke_text
    # max_tokens omitted — invoke_text uses model_out_limit(model) per-attempt.
    text, _usage = invoke_text(
        stage="atlas_glossary",
        system=_EXTRACT_SYSTEM,
        user=user_text,
        temperature=0.0,
        tenant_id=tenant_id,
        project_id=project_id,
    )
    if not text:
        return []

    if text.startswith("```"):
        text = text.split("\n", 1)[1].rsplit("```", 1)[0]
    try:
        obj = json.loads(text)
        terms = obj.get("terms") or []
    except Exception:
        return []

    cleaned: list[dict[str, str]] = []
    seen: set[str] = set()
    for t in terms:
        if not isinstance(t, dict):
            continue
        term = (t.get("term") or "").strip().lower()
        hint = (t.get("hint") or "").strip()
        if not term or len(term) < 3 or len(term) > 80:
            continue
        # Filter obvious code-shaped tokens.
        if any(c in term for c in "()<>{}[]") or term.endswith("()"):
            continue
        if term in seen:
            continue
        seen.add(term)
        cleaned.append({"term": term, "hint": hint[:240]})
        if len(cleaned) >= 25:
            break
    return cleaned


# ── Term → atlas-node matching ────────────────────────────────────────────


def match_term_to_atlas_nodes(
    term: str,
    *,
    tenant_id: str,
    workspace_id: str,
    hint: str = "",
    k: int = 8,
) -> list[dict[str, Any]]:
    """Semantic match: embed (term + hint), then top-K cosine against
    description_embedding (preferred) or signature embedding."""
    from atlas.db import tenant_cursor
    from atlas.embeddings import embed_text

    query = term if not hint else f"{term}: {hint}"
    qvec = embed_text(query, tenant_id=tenant_id)
    if qvec is None:
        return []
    emb_repr = "[" + ",".join(repr(float(x)) for x in qvec) + "]"

    with tenant_cursor(tenant_id) as cur:
        cur.execute(
            """
            SELECT id, kind, name, file_path, project_id,
                   description,
                   1 - LEAST(
                       COALESCE(description_embedding <=> %s::vector, 2),
                       COALESCE(embedding             <=> %s::vector, 2)
                   ) AS score
            FROM project_atlas
            WHERE tenant_id = %s AND workspace_id = %s
              AND kind NOT IN ('business_term', 'topic',
                                'project_summary', 'workspace_summary')
              AND (embedding IS NOT NULL OR description_embedding IS NOT NULL)
            ORDER BY LEAST(
                COALESCE(description_embedding <=> %s::vector, 2),
                COALESCE(embedding             <=> %s::vector, 2)
            )
            LIMIT %s
            """,
            (emb_repr, emb_repr, tenant_id, workspace_id,
             emb_repr, emb_repr, k),
        )
        return [dict(r) for r in (cur.fetchall() or [])]


def upsert_business_term(
    *,
    tenant_id: str,
    workspace_id: str,
    project_id: str,           # bookkeeping — terms span workspace but
                               # need to live under some project
    term: str,
    description: str = "",
    source: str = "manual",
    auto_match: bool = True,
    match_threshold: float = 0.55,
) -> dict[str, Any]:
    """Create or update a business_term atlas node + link it to the
    top matching code nodes via `mentions` edges.

    Returns {term, node_id, matches: [{atlas_id, score, kind, name}, ...]}.
    """
    from atlas.db import tenant_cursor, upsert_link, upsert_node
    from atlas.embeddings import embed_text

    term_norm = term.strip().lower()
    if not term_norm:
        return {"ok": False, "error": "empty term"}

    desc = description.strip() or f"Business term: {term_norm}"
    qvec = embed_text(f"{term_norm}: {desc}", tenant_id=tenant_id, project_id=project_id)

    node = upsert_node(
        tenant_id,
        workspace_id=workspace_id,
        project_id=project_id,
        repo_name="<glossary>",
        kind="business_term",
        name=term_norm,
        file_path=f"__atlas__/glossary/{term_norm}",
        line_start=0,
        line_end=0,
        signature=None,
        attrs={"source": source},
        embedding=qvec,
        description=desc,
        description_embedding=qvec,  # same vector, single source of truth
        auto_embed=False,
        auto_summarize=False,
    )
    term_node_id = node.id if node else None

    matches: list[dict[str, Any]] = []
    if auto_match and term_node_id is not None:
        candidates = match_term_to_atlas_nodes(
            term_norm,
            tenant_id=tenant_id, workspace_id=workspace_id,
            hint=desc, k=10,
        )
        # Filter by threshold + emit `mentions` links.
        for c in candidates:
            score = float(c.get("score") or 0)
            if score < match_threshold:
                continue
            try:
                upsert_link(
                    tenant_id,
                    workspace_id=workspace_id,
                    src_atlas_id=term_node_id,
                    dst_atlas_id=c["id"],
                    link_type="mentions",
                    confidence=score,
                    evidence={
                        "source": source,
                        "score":  round(score, 3),
                        "matched_via": "description_embedding",
                    },
                )
                matches.append({
                    "atlas_id": c["id"],
                    "score":    round(score, 3),
                    "kind":     c["kind"],
                    "name":     c["name"],
                    "file":     c["file_path"],
                })
            except Exception as _link_err:
                _log.warning(
                    "glossary upsert_link failed (term=%r → %s): %s",
                    term_norm, c.get("id"), _link_err,
                )

    return {
        "ok":       True,
        "term":     term_norm,
        "node_id":  term_node_id,
        "matches":  matches,
        "source":   source,
    }


# ── Bootstrap: extract terms from a workspace's available sources ────────


def bootstrap_workspace_glossary(
    tenant_id: str,
    workspace_id: str,
    *,
    sources: Optional[list[str]] = None,
    max_terms: int = 100,
) -> dict[str, Any]:
    """Seed the glossary for a workspace by extracting terms from
    available sources (README files, project descriptions, recent
    spec user-messages) and upserting business_term nodes for each.

    Returns a summary of terms found + linked.
    """
    if sources is None:
        sources = ["project_narratives", "recent_specs"]

    found: list[tuple[str, str, str]] = []  # (term, hint, source_label)

    # ── Source 1: existing project_summary descriptions ──────────────
    if "project_narratives" in sources:
        from atlas.db import tenant_cursor
        with tenant_cursor(tenant_id) as cur:
            cur.execute(
                """
                SELECT project_id, description
                FROM project_atlas
                WHERE tenant_id = %s AND workspace_id = %s
                  AND kind = 'project_summary'
                  AND description IS NOT NULL
                """,
                (tenant_id, workspace_id),
            )
            for r in cur.fetchall() or []:
                terms = extract_terms(
                    r["description"],
                    source_label=f"project_narrative/{r['project_id']}",
                    tenant_id=tenant_id, project_id=r["project_id"],
                )
                for t in terms:
                    found.append((t["term"], t["hint"], f"project:{r['project_id']}"))

    # ── Source 2: recent spec user_messages for THIS tenant ──────────
    if "recent_specs" in sources:
        import db as _db
        try:
            with _db.get_cursor() as cur:
                cur.execute(
                    """
                    SELECT user_message
                    FROM specs
                    WHERE tenant_id = %s
                      AND user_message IS NOT NULL
                      AND length(user_message) > 40
                      AND created_at > NOW() - INTERVAL '180 days'
                    ORDER BY created_at DESC
                    LIMIT 80
                    """,
                    (tenant_id,),
                )
                rows = cur.fetchall() or []
        except Exception as e:
            _log.warning("glossary bootstrap: specs query failed: %s", e)
            rows = []

        # Concatenate user messages into bundles of ~6K chars and extract
        # from each bundle — cheaper than per-spec Haiku calls.
        bundle = ""
        for r in rows:
            msg = (r["user_message"] or "")[:1500]
            if len(bundle) + len(msg) > 6000:
                terms = extract_terms(
                    bundle, source_label="recent_specs_bundle",
                    tenant_id=tenant_id,
                )
                for t in terms:
                    found.append((t["term"], t["hint"], "spec_message"))
                bundle = msg
            else:
                bundle = (bundle + "\n\n" + msg) if bundle else msg
        if bundle.strip():
            terms = extract_terms(
                bundle, source_label="recent_specs_bundle",
                tenant_id=tenant_id,
            )
            for t in terms:
                found.append((t["term"], t["hint"], "spec_message"))

    # ── Dedupe + cap ─────────────────────────────────────────────────
    seen_terms: dict[str, tuple[str, str]] = {}  # term → (hint, source)
    for term, hint, src in found:
        if term not in seen_terms or len(hint) > len(seen_terms[term][0]):
            seen_terms[term] = (hint, src)
        if len(seen_terms) >= max_terms:
            break

    # Resolve a project_id for bookkeeping (terms exist workspace-wide
    # but the schema requires a project_id; pick the largest project).
    project_id = ""
    try:
        from atlas.db import tenant_cursor
        with tenant_cursor(tenant_id) as cur:
            cur.execute(
                """
                SELECT project_id, COUNT(*) AS n
                FROM project_atlas
                WHERE tenant_id = %s AND workspace_id = %s
                GROUP BY project_id
                ORDER BY n DESC LIMIT 1
                """,
                (tenant_id, workspace_id),
            )
            row = cur.fetchone()
            if row:
                project_id = row["project_id"]
    except Exception:
        pass
    if not project_id:
        return {"ok": False, "error": "no project_id resolved"}

    # ── Upsert each term + auto-match to code ────────────────────────
    upserted: list[dict[str, Any]] = []
    for term, (hint, src) in seen_terms.items():
        try:
            r = upsert_business_term(
                tenant_id=tenant_id, workspace_id=workspace_id,
                project_id=project_id,
                term=term, description=hint, source=src,
                auto_match=True,
            )
            upserted.append(r)
        except Exception as e:
            _log.warning(
                "glossary bootstrap: upsert(%s) failed: %s", term, e,
            )
    return {
        "ok": True,
        "tenant_id": tenant_id,
        "workspace_id": workspace_id,
        "terms_extracted": len(seen_terms),
        "terms_upserted":  len(upserted),
        "terms": [
            {"term": r["term"], "matches": len(r["matches"])}
            for r in upserted
        ],
    }
