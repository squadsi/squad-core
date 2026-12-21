"""indexer.coverage — indexable files the index never received (2026-10-29).

A delta pass only re-reads the files a commit touched. Anything the index
MISSED earlier — a folder the old substring skip rule dropped
(``funnel-builder`` ⊃ "build"), files lost to a watchdog kill / a deploy
restart mid-pass — stayed missing forever, because no later commit touches
them. This module reconciles: walk the clone (paths + sizes only, no reads),
apply the CURRENT skip/extension rules, subtract what code_index (FTS) and the
atlas `file` nodes already hold, and hand the gap to the delta as extra
"changed" files (capped per pass, so a big gap heals over a few passes instead
of one heavy run). The counts are emitted as ``coverage.reconciled`` so Ops
can show indexed / indexable per repo.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Callable, Iterable

from observability.logging import get_logger

_log = get_logger("squadcode.indexer.coverage")


def cap() -> int:
    return 400


def enabled() -> bool:
    return True


def wanted_fn(skip_paths, code_exts, infra_names, max_file_size) -> Callable[[str, int], bool]:
    """Would a FULL walk index this path today? (same rules as scanner's walk)."""
    from indexer import atlas_lane as _lane  # noqa: PLC0415
    from indexer.skip_paths import is_skipped  # noqa: PLC0415

    def _wanted(rel: str, size: int) -> bool:
        if is_skipped(rel, skip_paths):
            return False
        name = rel.rsplit("/", 1)[-1]
        if not any(rel.endswith(ext) for ext in code_exts) and name not in infra_names:
            return False
        return size <= max_file_size or _lane.large_candidate(rel, size)
    return _wanted


def stamp_meta(get_db, project_id: str, repo_name: str, full_repo: str, file_count: int,
               sha, branch, tenant_id, *, ev=None) -> bool:
    """Persist the indexed commit (+branch) for a repo. Never raises → bool."""
    try:
        d = get_db()
        try:
            if not tenant_id and hasattr(d, "cursor"):
                # Tenant unknown: advance the EXISTING row only — the upsert's INSERT arm
                # violates index_meta.tenant_id NOT NULL (loopfix 2026-11-10).
                d.cursor.execute(
                    "UPDATE index_meta SET last_indexed_sha = COALESCE(%s, last_indexed_sha), "
                    "last_indexed_branch = COALESCE(%s, last_indexed_branch), file_count = %s, "
                    "indexed_at = NOW() WHERE project_id = %s AND repo_name = %s",
                    (sha, branch, int(file_count or 0), project_id, repo_name))
            else:
                d.update_meta(project_id, repo_name, full_repo, int(file_count or 0),
                              last_indexed_sha=sha, last_indexed_branch=branch,
                              tenant_id=tenant_id or None)
            d.commit()
        finally:
            d.close()
        return True
    except Exception as e:  # noqa: BLE001
        _log.warning("index_meta_stamp_failed", repo=repo_name, error=f"{type(e).__name__}: {str(e)[:160]}")
        if ev is not None:
            ev(project_id, "meta.stamp_failed", repo_name=repo_name, level="warn",
               message="index_meta SHA stamp failed", error=str(e)[:300])
        return False


def indexable_paths(clone_path, *, wanted: Callable[[str, int], bool]) -> list[str]:
    """Repo-relative paths (/-separated) of every file `wanted(rel, size)` accepts."""
    root = Path(clone_path)
    out: list[str] = []
    for fp in root.rglob("*"):
        try:
            if not fp.is_file():
                continue
            rel = str(fp.relative_to(root)).replace(os.sep, "/")
            if rel.startswith(".git/"):
                continue
            if wanted(rel, fp.stat().st_size):
                out.append(rel)
        except OSError as e:
            _log.debug("coverage_walk_unreadable", error=type(e).__name__)
            continue
    return out


def indexed_paths(project_id: str, repo_name: str) -> set[str]:
    """Base paths present in code_index (chunks '#L…' folded) ∪ atlas file nodes."""
    import db as _db  # noqa: PLC0415
    have: set[str] = set()
    with _db.get_cursor() as cur:
        cur.execute(
            "SELECT DISTINCT split_part(file_path, '#', 1) AS p FROM code_index "
            "WHERE project_id = %s AND repo_name = %s", (project_id, repo_name))
        have.update((r.get("p") if isinstance(r, dict) else r[0]) for r in (cur.fetchall() or []))
        cur.execute(
            "SELECT DISTINCT file_path AS p FROM project_atlas "
            "WHERE project_id = %s AND repo_name = %s AND kind = 'file'", (project_id, repo_name))
        have.update((r.get("p") if isinstance(r, dict) else r[0]) for r in (cur.fetchall() or []))
    have.discard(None)
    return have


def gap(indexable: Iterable[str], indexed: set[str], already: Iterable[str] = (),
        limit: int | None = None) -> tuple[list[str], int]:
    """Pure: (files to add this pass, total missing). Sorted so passes are stable."""
    skip = set(already or ())
    missing = sorted(p for p in set(indexable) if p not in indexed and p not in skip)
    n = len(missing)
    lim = cap() if limit is None else limit
    return missing[:lim], n


def reconcile(clone_path, project_id: str, repo_name: str, *, wanted, already=(), ev=None) -> list[str]:
    """Extra paths for this delta pass (never raises; [] when disabled/failing)."""
    try:
        idx = indexable_paths(clone_path, wanted=wanted)
        have = indexed_paths(project_id, repo_name)
        add, missing = gap(idx, have, already)
        covered = len([p for p in idx if p in have])
        if ev is not None:
            ev(project_id, "coverage.reconciled", repo_name=repo_name,
               message=(f"Coverage {covered}/{len(idx)} indexable files indexed; "
                        f"{missing} missing → healing {len(add)} this pass"),
               details={"indexable": len(idx), "indexed": covered, "missing": missing,
                        "healing": len(add), "sample": add[:10]})
        return add
    except Exception as e:  # noqa: BLE001 — coverage is a heal, never a blocker
        _log.warning("coverage_reconcile_failed", repo=repo_name, error=f"{type(e).__name__}: {str(e)[:160]}")
        return []
