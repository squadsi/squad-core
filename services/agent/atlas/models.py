"""Atlas data models.

Boring dataclasses on purpose. The interesting work is in db.py +
the RLS policies. These types just give the rest of the pipeline a
typed handle on what's in the table.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Optional

# Kept in lock-step with the CHECK constraint atlas_kind_valid in
# migration 036. Adding a new kind = a new migration AND an entry here.
AtlasKind = Literal[
    "file", "function", "class", "endpoint", "db_table",
    "db_query", "route", "caller", "env_var", "config",
]

# Kept in lock-step with atlas_link_type_valid in migration 036.
AtlasLinkType = Literal[
    "endpoint_reads_table", "endpoint_writes_table",
    "shares_table", "frontend_calls_endpoint",
    "imports", "calls", "extends",
]


@dataclass(slots=True)
class AtlasNode:
    """One row in project_atlas.

    Created by language extractors (Phase 2) and read by every
    reasoner via the atlas.lookup / atlas.endpoint / atlas.table tools
    (Phase 4). Never instantiated outside this module — the only
    blessed constructor is the row factory in atlas.db.
    """
    id: int
    tenant_id: str
    workspace_id: str
    project_id: str
    repo_name: str
    kind: AtlasKind
    name: str
    file_path: str
    line_start: Optional[int] = None
    line_end: Optional[int] = None
    signature: Optional[str] = None
    attrs: dict[str, Any] = field(default_factory=dict)
    embedding: Optional[list[float]] = None
    indexed_at: Optional[datetime] = None
    # Plan A (2026-05-26): cached source lines from line_start..line_end,
    # capped at ~40 lines by the extractor. Populated by the indexer's
    # extractor pass when the node's body is small enough to be useful
    # inline; otherwise None. Discovery's `atlas_lookup(include_body=True)`
    # returns this so the model can inspect bodies without cloning the
    # repo + calling `read_file`.
    body_snippet: Optional[str] = None


@dataclass(slots=True)
class AtlasLink:
    """One row in project_atlas_links — an edge between two nodes.

    Cross-project links travel WITHIN one workspace only (enforced by
    app-layer + RLS). Confidence is empirical: 1.0 for exact-name
    table matches, cosine score for embedding-fuzzy matches. NEVER an
    LLM-claimed number — the whole point of the atlas is to ground
    confidence in evidence.
    """
    id: int
    tenant_id: str
    workspace_id: str
    src_atlas_id: int
    dst_atlas_id: int
    link_type: AtlasLinkType
    confidence: float
    evidence: dict[str, Any] = field(default_factory=dict)
    created_at: Optional[datetime] = None
