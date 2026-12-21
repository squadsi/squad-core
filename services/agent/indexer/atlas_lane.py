"""indexer.atlas_lane - the atlas side of an index pass (2026-10-22 atlas accuracy).

Split out of indexer/scanner.py (god-module ratchet). Owns:
  * the atlas-only LARGE-FILE lane: hand-written source between MAX_FILE_SIZE
    (100 KB, which protects FTS chunking + Bedrock embeddings) and
    SQ_ATLAS_MAX_FILE_BYTES (2 MB) is extracted into the atlas only. Before this,
    v1API's 253-route API.cs (199 KB), CourseController.cs (426 KB), a 146 KB EF
    DataContext and a 239 KB Django models.py were invisible to the atlas.
    Generated code (EF migrations/designers, minified bundles) stays out; big
    TS/JS is admitted only when it is a route-bearing server file outside asset
    dirs.
  * the COMPLETE route-candidate file set handed to the repo-level route
    resolver (atlas.routes), so a DELTA pass still sees every controller / urls
    module / router and can prune stale endpoints repo-wide;
  * running atlas extraction for one repo (per-file nodes + route pass +
    removal of rows for deleted / no-longer-indexable files).
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.indexer.atlas_lane")

ATLAS_LARGE_EXTS = (".cs", ".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
_GENERATED_RE = re.compile(
    r"\.Designer\.cs$|ModelSnapshot\.cs$|\.g\.cs$|\.g\.i\.cs$|(^|/)Migrations/|\.min\.|\.bundle\.|\.generated\.",
    re.IGNORECASE,
)
_ASSET_DIR_RE = re.compile(r"(^|/)(assets|static|public|wwwroot|lib|libs|third[_-]?party)/", re.IGNORECASE)


def max_bytes() -> int:
    try:
        return int(os.getenv("SQ_ATLAS_MAX_FILE_BYTES", "2000000") or 2_000_000)
    except ValueError:
        _log.warning("atlas_max_file_bytes_invalid", value=os.getenv("SQ_ATLAS_MAX_FILE_BYTES"))
        return 2_000_000


def large_ok(rel_path: str, size: int, text: Optional[str] = None) -> bool:
    """Should a file over MAX_FILE_SIZE still be extracted into the atlas?"""
    if size > max_bytes():
        return False
    rp = rel_path.replace("\\", "/")
    low = rp.lower()
    if not low.endswith(ATLAS_LARGE_EXTS) or _GENERATED_RE.search(rp):
        return False
    if low.endswith((".cs", ".py")):
        return True
    if _ASSET_DIR_RE.search(rp) or text is None:
        return False
    from atlas.routes import is_candidate  # noqa: PLC0415
    return bool(is_candidate(rp, text)) and "\n" in text[:5000]


def large_candidate(rel_path: str, size: int) -> bool:
    """Path+size-only twin of large_ok (no read): .cs/.py under the cap that are
    not generated. Used by the coverage heal, which never reads file bodies."""
    if size > max_bytes():
        return False
    rp = rel_path.replace("\\", "/")
    return rp.lower().endswith((".cs", ".py")) and not _GENERATED_RE.search(rp)


def _skipped(rel: str, skip_paths) -> bool:
    from indexer.skip_paths import is_skipped  # noqa: PLC0415
    return is_skipped(rel, skip_paths)


def read_large(fp: Path, rel_path: str, size: int) -> Optional[str]:
    """Text of an oversized file when the atlas-only lane accepts it, else None."""
    if size > max_bytes():
        return None
    try:
        text = fp.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        _log.warning("atlas_large_read_failed", file=rel_path, error=str(e)[:160])
        return None
    return text if large_ok(rel_path, size, text) else None


def route_files(clone_path, skip_paths, preloaded: Optional[dict] = None, base_cap: int = 100_000) -> tuple[list, bool]:
    """Every route-candidate source file in the clone. -> (files, complete)."""
    from atlas.routes import is_candidate  # noqa: PLC0415
    out: list = []
    preloaded = preloaded or {}
    cap = max(max_bytes(), base_cap)
    unreadable = 0
    try:
        for fp in Path(clone_path).rglob("*"):
            if not fp.is_file():
                continue
            rel = str(fp.relative_to(clone_path)).replace(os.sep, "/")
            if not rel.lower().endswith(ATLAS_LARGE_EXTS) or _skipped(rel, skip_paths):
                continue
            text = preloaded.get(rel)
            if text is None:
                try:
                    if fp.stat().st_size > cap:
                        continue
                    text = fp.read_text(encoding="utf-8", errors="replace")
                except OSError as e:
                    unreadable += 1
                    _log.debug("atlas_route_walk_unreadable_file", file=rel, error=str(e)[:120])
                    continue
            if is_candidate(rel, text):
                out.append((rel, text))
    except Exception as e:  # noqa: BLE001 - walk failure: route set unknown -> no prune
        _log.warning("atlas_route_walk_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
        return [], False
    if unreadable:
        _log.info("atlas_route_walk_unreadable", files=unreadable)
    return out, True


def link_files(clone_path, skip_paths, preloaded: Optional[dict] = None,
               total_cap: int = 120_000_000, max_files: int = 25_000) -> tuple[list, bool]:
    """Every analysable source file in the clone for endpoint -> table linkage
    (services / repositories / models / DbContexts / schema.prisma live outside
    the route-candidate set). -> (files, complete). Bounded: per-file cap = the
    large-file lane cap, total bytes + file count capped (incomplete -> the
    analyser still runs, links it cannot prove stay 'unresolved')."""
    from atlas.routes import is_excluded  # noqa: PLC0415
    out: list = []
    preloaded = preloaded or {}
    cap = max(max_bytes(), 100_000)
    total = 0
    complete = True
    try:
        for fp in Path(clone_path).rglob("*"):
            if not fp.is_file():
                continue
            rel = str(fp.relative_to(clone_path)).replace(os.sep, "/")
            low = rel.lower()
            if not (low.endswith(ATLAS_LARGE_EXTS) or low.endswith(".prisma")) or low.endswith(".d.ts"):
                continue
            if _skipped(rel, skip_paths) or is_excluded(rel) or _GENERATED_RE.search(rel):
                continue
            text = preloaded.get(rel)
            if text is None:
                try:
                    if fp.stat().st_size > cap:
                        continue
                    text = fp.read_text(encoding="utf-8", errors="replace")
                except OSError as e:
                    _log.debug("atlas_link_walk_unreadable_file", file=rel, error=str(e)[:120])
                    continue
            total += len(text)
            if total > total_cap or len(out) >= max_files:
                complete = False
                break
            out.append((rel, text))
    except Exception as e:  # noqa: BLE001 - walk failure: analyse nothing rather than guess
        _log.warning("atlas_link_walk_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
        return [], False
    return out, complete


def run_atlas_pass(
    *,
    project_id: str,
    repo_name: str,
    clone_path,
    files: list,
    extra: list,
    removed: list,
    skip_paths,
    log: Callable[[str], None],
    ev: Callable[..., None],
) -> bool:
    """Atlas extraction for one repo. Non-critical: any failure is logged and
    reported as atlas.failed; the index pass still ships FTS + embeddings.
    Returns False ONLY when extraction failed (the caller then keeps the old
    index SHA on a delta so the next run retries); True on success or skip."""
    try:
        import db as _db_atlas  # noqa: PLC0415
        proj = _db_atlas.get_project(project_id) or {}
        t_id, w_id = proj.get("tenant_id"), proj.get("workspace_id")
        if not (t_id and w_id):
            log(f"atlas: skipping — project has no tenant_id/workspace_id (project_id={project_id[:18]})")
            ev(project_id, "atlas.skipped", repo_name=repo_name, level="warn",
               message="Atlas skipped — project missing tenant_id/workspace_id")
            return True
        from atlas.extractors import extract_for_repo  # noqa: PLC0415
        atlas_files = list(files) + list(extra)
        rfiles, complete = (None, False)
        lfiles, lcomplete = (None, False)
        rfiles, complete = route_files(clone_path, skip_paths, preloaded=dict(atlas_files))
        lfiles, lcomplete = link_files(clone_path, skip_paths, preloaded=dict(atlas_files))
        if extra:
            log(f"atlas: +{len(extra)} large source files (atlas-only lane)")
        n = extract_for_repo(
            tenant_id=t_id, workspace_id=w_id, project_id=project_id, repo_name=repo_name,
            files=atlas_files, route_files=rfiles if complete else None,
            routes_complete=complete, removed_files=removed,
            link_files=lfiles or None, links_complete=lcomplete,
        )
        log(f"atlas: extracted {n} nodes from {repo_name}")
        ev(project_id, "atlas.complete", repo_name=repo_name,
           message=f"Extracted {n} atlas nodes", details={"nodes": n, "large_files": len(extra)})
        # Projects code map freshness: links of
        # this repo are re-resolved; vanished items are marked stale, not deleted.
        from initiatives import code_map as _code_map  # noqa: PLC0415
        _code_map.refresh_after_reindex(tenant_id=t_id, project_id=project_id, repo_name=repo_name)
        return True
    except Exception as atlas_err:  # noqa: BLE001
        log(f"atlas extraction failed (non-critical): {atlas_err}")
        ev(project_id, "atlas.failed", repo_name=repo_name, level="warn",
           message="Atlas extraction failed (non-critical)", error=str(atlas_err)[:300])
        return False
