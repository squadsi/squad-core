"""initiatives/code_links.py — STABLE keys for project ↔ code links (R1.6).

Atlas row ids are regenerated on every reindex, so initiative_code_links
never stores them as identity. The identity of a code item is
(project_id, repo_name, kind, file_path, name) — the same tuple the atlas
upsert conflict key uses minus the line number (a symbol that moves lines is
the same item). The key is a short, versioned hash of that tuple.
"""
from __future__ import annotations

import hashlib

KEY_VERSION = "ak1"
LINK_SOURCES = ("inventory", "manual", "spec")
LINK_STATUSES = ("proposed", "confirmed", "rejected")


def _norm(v) -> str:
    return str(v or "").strip()


def atlas_key(*, project_id: str, repo_name: str, kind: str, name: str,
              file_path: str = "") -> str:
    """Deterministic key for a code item; independent of atlas ids and line
    numbers. Paths are normalised to POSIX separators without a leading ./"""
    if not _norm(project_id) or not _norm(kind) or not (_norm(name) or _norm(file_path)):
        raise ValueError("atlas_key: project_id, kind and name|file_path are required")
    fp = _norm(file_path).replace("\\", "/")
    while fp.startswith("./"):
        fp = fp[2:]
    raw = "\x1f".join((_norm(project_id), _norm(repo_name), _norm(kind).lower(), fp,
                       _norm(name)))
    return f"{KEY_VERSION}_{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:40]}"


def key_for_node(node) -> str:
    """atlas_key for an AtlasNode (or any object/dict with the same fields)."""
    get = (node.get if isinstance(node, dict) else lambda k: getattr(node, k, None))
    return atlas_key(project_id=get("project_id"), repo_name=get("repo_name"),
                     kind=get("kind"), name=get("name"), file_path=get("file_path"))
