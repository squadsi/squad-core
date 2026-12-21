"""indexer.skip_paths — which repo paths the indexer never reads (2026-10-29).

The old rule was a SUBSTRING test — ``any(skip in rel_path for skip in
SKIP_PATHS)`` — so the entry ``"build"`` also dropped every path that merely
CONTAINS those letters: ``src/app/views/admin/funnel-builder/**`` (Acme
Main App: the whole funnel builder was invisible to the atlas, FTS, vibe files
and graph — Squad then built a second funnel builder from scratch),
``BuildService.cs``, ``rebuild-cache.ts``; ``"dist"`` dropped ``distribution/``;
``"target"`` dropped ``TargetGroups.cs``; ``"vendor"`` dropped
``VendorController.cs``; ``"coverage"`` dropped ``CoveragePolicy.cs``.

Now each entry is matched by its SHAPE:
  * a directory name (``build``, ``node_modules``, ``.git``, ``.next`` …) skips
    the path only when one of its DIRECTORY SEGMENTS equals it exactly;
  * a file name (``package-lock.json``, ``yarn.lock`` …) skips only that file;
  * a generated-file marker (``.min.js``, ``.min.css``, ``.bundle.js``) skips
    file NAMES that contain it.
"""
from __future__ import annotations

from typing import Iterable


def _kind(entry: str) -> str:
    """'marker' (.min.js), 'file' (package-lock.json) or 'dir' (build, .git)."""
    if entry.startswith(".") and entry.count(".") >= 2:
        return "marker"
    if not entry.startswith(".") and "." in entry:
        return "file"
    return "dir"


def is_skipped(rel_path: str, skip_paths: Iterable[str]) -> bool:
    """True when ``rel_path`` (repo-relative, / or \\ separated) must not be indexed."""
    p = (rel_path or "").replace("\\", "/").strip("/")
    if not p:
        return False
    parts = p.split("/")
    dirs, name = parts[:-1], parts[-1]
    for entry in skip_paths:
        if not entry:
            continue
        k = _kind(entry)
        if k == "dir":
            if entry in dirs:
                return True
        elif k == "file":
            if name == entry:
                return True
        elif entry in name:
            return True
    return False


def legacy_is_skipped(rel_path: str, skip_paths: Iterable[str]) -> bool:
    """The pre-2026-10-29 substring rule — kept ONLY for coverage measurement."""
    return any(s in (rel_path or "") for s in skip_paths)
