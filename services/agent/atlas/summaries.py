"""atlas/summaries.py — LLM-generated summaries for atlas nodes.

Phase 5A (2026-05-14). Each function / class / endpoint / db_table /
project / workspace gets a 1-3 sentence purpose summary written by
Haiku 4.5 (via Bedrock). The summary is stored in
project_atlas.description AND embedded separately into
project_atlas.description_embedding, giving atlas_search a
"meaning-aware" search target instead of just the symbol identity.

Per-kind prompt templates: a function summary cares about what the
function DOES; a db_table summary cares about what the table
REPRESENTS; an endpoint summary cares about WHO calls it and WHEN.
Treating them all identically would waste tokens on irrelevant detail.

Cost: summaries run on the `atlas_summary` stage model (light tier of the
chosen preset) and are metered like every other stage. A typical node is
~300 input / ~100 output tokens; multiply by your model's list price
(model_presets/prices.json) for a one-time estimate.

NEVER raises into write paths — failure returns ("", None) so the
node still upserts (description just stays NULL until next backfill).
Cost is metered as stage='atlas_summary' for visibility.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

_log = logging.getLogger(__name__)


# ── per-kind prompt templates ────────────────────────────────────────────
#
# Each prompt receives a `{ctx}` placeholder with a compact JSON blob
# representing the node's structural attrs. The prompts are deliberately
# short — Haiku at $0.80 input means even a 1K-token system prompt × 20K
# nodes = $16 just in system overhead. We instead pass a JSON-shaped
# context and ask for terse, factual output.

_SYSTEM_BASE = (
    "You write 1-3 sentence factual summaries of code artifacts. "
    "Output ONLY the summary text — no preamble, no quotes, no markdown. "
    "Be concrete: name what the code does, not what category it belongs to. "
    "If a docstring is provided, paraphrase it; do NOT copy verbatim. "
    "Avoid filler like 'this function' or 'it appears to'. Lead with the verb."
)

_PER_KIND_PROMPT: dict[str, str] = {
    "function": (
        "Code artifact: function\n"
        "{ctx}\n\n"
        "Write a 1-2 sentence summary of what this function DOES. "
        "If the call list and signature suggest a specific responsibility "
        "(validate / transform / fetch / persist), name it. "
        "Max 240 chars."
    ),
    "class": (
        "Code artifact: class\n"
        "{ctx}\n\n"
        "Write a 1-2 sentence summary of this class's RESPONSIBILITY. "
        "What is it the unit of? Examples: 'authentication service', "
        "'order DTO', 'background job runner'. "
        "Max 240 chars."
    ),
    "endpoint": (
        "Code artifact: HTTP endpoint\n"
        "{ctx}\n\n"
        "Write a 1-2 sentence summary of what this endpoint DOES (read or "
        "write what data, on behalf of whom, with what auth). "
        "Max 280 chars."
    ),
    "db_table": (
        "Code artifact: database table\n"
        "{ctx}\n\n"
        "Write a 1-2 sentence summary of what this table REPRESENTS in the "
        "domain. From the column names + types, infer the entity it models. "
        "Max 220 chars."
    ),
    "db_query": (
        "Code artifact: SQL query\n"
        "{ctx}\n\n"
        "Write a single sentence explaining what this query produces (for "
        "SELECT) or changes (for INSERT/UPDATE/DELETE). "
        "Max 180 chars."
    ),
    "project_summary": (
        "You are summarizing a software project from its STATIC INDEX. "
        "The JSON below is the COMPLETE, AUTHORITATIVE catalog of every "
        "code artifact in this project — endpoints, classes, db tables, "
        "topic labels (auto-discovered from semantic clustering). You "
        "have full visibility into what the project contains; this IS "
        "the data, you don't need source files.\n\n"
        "Catalog:\n{ctx}\n\n"
        "Write a 3-5 sentence narrative of what this project IS and "
        "DOES, inferred from the catalog. Mention: primary stack "
        "(from file extensions, repo name, table ORM), domain coverage "
        "(from topic labels + table names + endpoint paths), API surface "
        "size (endpoint count), notable integrations (from class/file names). "
        "Be concrete and confident — never say 'I don't have access' or "
        "'the context is limited'. The catalog IS the source of truth. "
        "Max 700 chars. Flowing prose, no bullet lists."
    ),
    "workspace_summary": (
        "You are summarizing a workspace (multi-project system) from "
        "its STATIC INDEX. The JSON below is the COMPLETE, AUTHORITATIVE "
        "list of every project + their node counts + the topics "
        "auto-discovered across them. You have full visibility; this IS "
        "the data.\n\n"
        "Catalog:\n{ctx}\n\n"
        "Write a 3-5 sentence narrative of what this workspace is FOR "
        "and how its projects fit together, inferred from the catalog. "
        "Mention: the product the workspace serves (from project + repo "
        "names), what role each project plays (frontend vs backend vs "
        "admin from name conventions + topic distribution), the "
        "user-facing surface(s). Be concrete and confident — never say "
        "'I don't have access'. The catalog IS the source of truth. "
        "Max 800 chars. Flowing prose."
    ),
}


def _make_context(kind: str, name: str, file_path: str,
                  signature: Optional[str], attrs: Optional[dict]) -> str:
    """Build a compact JSON-ish context that fits in ~200 input tokens.

    Only the fields meaningful to THIS kind get included — sending the
    full attrs blob wastes ~30% of input on irrelevant fields.
    """
    import json as _j
    attrs = attrs or {}
    payload: dict[str, Any] = {"name": name, "file": file_path}
    if signature:
        payload["signature"] = signature[:240]

    if kind == "function":
        for k in ("params", "return_type", "is_async", "decorators",
                  "calls_to", "docstring", "owner_class"):
            if k in attrs and attrs[k]:
                v = attrs[k]
                if isinstance(v, list):
                    v = v[:10]
                if isinstance(v, str):
                    v = v[:200]
                payload[k] = v
    elif kind == "class":
        for k in ("bases", "methods", "decorators", "docstring",
                  "is_abstract", "is_component", "is_injectable", "namespace"):
            if k in attrs and attrs[k]:
                v = attrs[k]
                if isinstance(v, list):
                    v = v[:15]
                if isinstance(v, str):
                    v = v[:200]
                payload[k] = v
    elif kind == "endpoint":
        for k in ("method", "path", "handler", "controller",
                  "auth_required", "request_body", "response_type",
                  "response_model", "status_codes", "guards"):
            if k in attrs and attrs[k]:
                payload[k] = attrs[k]
    elif kind == "db_table":
        payload["orm"] = attrs.get("orm")
        cols = attrs.get("columns") or []
        # First 15 columns are usually enough to infer purpose.
        if isinstance(cols, list):
            payload["columns"] = cols[:15]
    elif kind == "db_query":
        for k in ("verb", "tables_referenced", "columns_read",
                  "columns_written", "joins", "cte_count"):
            if k in attrs and attrs[k]:
                v = attrs[k]
                if isinstance(v, list):
                    v = v[:8]
                payload[k] = v
    elif kind == "project_summary":
        # narratives.py passes the gathered project context as attrs.
        # Include all of it — this is THE data the prompt acts on.
        for k in ("project_id", "repos", "counts", "endpoints",
                  "classes", "tables", "topics"):
            if k in attrs and attrs[k]:
                v = attrs[k]
                if isinstance(v, list):
                    v = v[:20]
                payload[k] = v
    elif kind == "workspace_summary":
        for k in ("workspace_id", "projects", "project_count", "topics"):
            if k in attrs and attrs[k]:
                v = attrs[k]
                if isinstance(v, list):
                    v = v[:20]
                payload[k] = v

    # project_summary / workspace_summary need MORE room than function-
    # level summaries — they carry catalog counts, endpoints, topics.
    cap = 4000 if kind in ("project_summary", "workspace_summary") else 1400
    return _j.dumps(payload, default=str, ensure_ascii=False)[:cap]


def summarize_node(
    *,
    kind: str,
    name: str,
    file_path: str,
    signature: Optional[str] = None,
    attrs: Optional[dict] = None,
    spec_id: Optional[str] = None,
    tenant_id: Optional[str] = None,
    project_id: Optional[str] = None,
    model_id: Optional[str] = None,  # kept for back-compat; ignored — stage_model_config drives it
) -> str:
    """Return a 1-3 sentence summary for the node, or "" on any failure.

    Synchronous on purpose — extractors run in a tight loop and the call
    is fast (~300ms with Nova Lite, ~500ms with Haiku 4.5). For a
    batched async variant, see future `summarize_many` (not yet
    implemented).

    Model selection: driven by `stage_model_config` row `atlas_summary`
    (seeded by migration 048). Operator can flip primary from Nova Lite
    to Haiku 4.5 (or vice versa) via the admin Models panel — no deploy.

    Failures (Bedrock down, model rate-limited, parse error, schema
    drift) return "" and the node still upserts with no description.
    The `model_id` parameter is kept for back-compat with callers but
    is IGNORED — stage_model_config is the single source of truth per
    `feedback_db_is_only_model_source`.
    """
    prompt = _PER_KIND_PROMPT.get(kind)
    if not prompt:
        return ""  # Only summarize kinds with a template; skip file/route/etc.

    ctx = _make_context(kind, name, file_path, signature, attrs)
    user_text = prompt.replace("{ctx}", ctx)

    # Cost metering + stage tagging happen inside invoke_text.
    # max_tokens omitted — invoke_text uses model_out_limit(model) per-attempt.
    from atlas.llm_client import invoke_text
    summary, _usage = invoke_text(
        stage="atlas_summary",
        system=_SYSTEM_BASE,
        user=user_text,
        temperature=0.1,
        spec_id=spec_id,
        tenant_id=tenant_id,
        project_id=project_id,
    )
    if not summary:
        return ""

    # Trim to per-kind max length to keep attrs storage bounded.
    max_chars = {
        "function": 240, "class": 240, "endpoint": 280,
        "db_table": 220, "db_query": 180,
        "project_summary": 700, "workspace_summary": 800,
    }.get(kind, 300)
    summary = summary[:max_chars].strip()

    # Strip common LLM preamble even after the prompt asked for none.
    for prefix in (
        "Here's", "Here is", "This function", "This class", "This endpoint",
        "This table", "This query", "The function", "The class",
        "The endpoint", "Summary:", "**Summary",
    ):
        if summary.startswith(prefix):
            # Cut to first sentence-break or first colon, whichever comes first.
            for sep in (": ", " — ", " - "):
                if sep in summary:
                    summary = summary.split(sep, 1)[1].strip()
                    break
            break

    return summary


def embed_summary(text: str, *, tenant_id: Optional[str] = None,
                  project_id: Optional[str] = None,
                  spec_id: Optional[str] = None) -> Optional[list[float]]:
    """Embed the summary text (configured provider). Wraps atlas.embeddings.embed_text
    with the same cost-metering. Returns None on failure."""
    if not text or not text.strip():
        return None
    try:
        from atlas.embeddings import embed_text
        return embed_text(text, tenant_id=tenant_id, project_id=project_id, spec_id=spec_id)
    except Exception:
        return None
