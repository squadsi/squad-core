"""atlas — workspace knowledge graph.

The atlas is a persistent, multi-tenant graph of code artifacts:
files, functions, endpoints, db tables, and the cross-project links
between them. It exists so every reasoner in the pipeline (discovery,
spec_gen, analyzer, planner, executor) can query the SAME map instead
of each one re-discovering the codebase from scratch.

Public surface — keep this small. All reads + writes are tenant-scoped
and enforced by RLS at the DB layer plus app-layer assertions in db.py.

    from atlas import (
        AtlasNode,           # dataclass — one node row
        AtlasLink,           # dataclass — one edge row
        upsert_node,         # write a node (tenant-scoped)
        upsert_link,         # write a link (same-workspace check enforced)
        lookup,              # generic read (kind/name/keyword)
        endpoint,            # endpoint→handler+tables (read)
        table,               # table→endpoints reading/writing (read)
        links_for,           # all links src/dst-touching this node
        delete_project,      # cascade-clear when reindexing a project
    )

Tenancy contract — the ONE rule:
    Every public function takes tenant_id as the first positional
    argument. The function uses atlas.db.tenant_cursor(tenant_id) which
    SET LOCALs the squadcode.tenant_id session variable BEFORE issuing
    any SQL. RLS policies on project_atlas / project_atlas_links use
    current_setting('squadcode.tenant_id', true), so any cursor that
    forgets to call tenant_cursor() will see ZERO rows. Fail closed.
"""
from .db import (
    delete_project,
    endpoint,
    links_for,
    lookup,
    project_file_extensions,
    project_summaries,
    table,
    upsert_link,
    upsert_node,
)
from .linker import link_workspace
from .models import AtlasLink, AtlasNode
from .tools import build_atlas_tools

__all__ = [
    "AtlasNode",
    "AtlasLink",
    "upsert_node",
    "upsert_link",
    "lookup",
    "endpoint",
    "table",
    "links_for",
    "project_file_extensions",
    "project_summaries",
    "delete_project",
    "link_workspace",
    "build_atlas_tools",
]
