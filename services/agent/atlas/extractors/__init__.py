"""atlas.extractors — language-specific code → atlas-node converters.

Phase 2 surface. Each extractor takes one source file's text + path
and yields atomic atlas nodes (endpoint, db_table, function, class,
etc.). The dispatcher below picks an extractor by file extension and
runs it for every file in a repo.

Design constraints:
  - NEVER raise on bad source. A syntax-broken file = zero nodes,
    not an aborted index pass. Indexer needs to keep going.
  - NEVER write to the DB directly. Extractors return iterables of
    NodeSpec dicts; only the dispatcher (extract_for_repo) goes
    through atlas.upsert_node. That keeps tenant scoping in one place.
  - Stay stdlib. Python uses `ast`. C# uses regex. Tree-sitter is the
    Phase 2b upgrade path — adding it here would block this commit
    behind a dep audit + Docker rebuild we don't need tonight.
"""
from __future__ import annotations

import os
import re
import time
from typing import Any, Iterable, Optional

from .. import routes as _routes
from .. import upsert_node
from ..db import (
    delete_nodes_for_files,
    delete_stale_endpoints_after_pass,
    delete_stale_nodes_after_pass,
    tenant_cursor,
)
from . import csharp, python, typescript

# Plan A (2026-05-26): cap on cached body snippets. 40 lines is enough
# for the typical small handler / interface / dataclass that discovery
# wants to inspect inline; longer bodies fall through to the lazy
# `read_file` path (still cheap once the repo is cloned eagerly by
# Plan B). Bumping this raises Atlas table size + token cost on every
# include_body=true response — change deliberately, not casually.
_SNIPPET_MAX_LINES = 40

# Kinds that don't have a meaningful "body" to cache. env_var / config
# / file are pure metadata anchors; route is a URL string. Snippetting
# them would just store noise and waste rows. Functions, classes,
# endpoints, db_tables, db_queries all have real bodies worth caching.
_SNIPPET_SKIP_KINDS = frozenset({"file", "route", "env_var", "config", "caller"})


def _capture_snippet(
    file_lines: list[str],
    kind: str,
    line_start: int | None,
    line_end: int | None,
) -> str | None:
    """Slice `file_lines` for the [line_start, line_end] range, capped at
    `_SNIPPET_MAX_LINES`. Returns None when the snippet would be empty
    or the kind doesn't warrant caching.

    Truncation gets a single trailing marker line so the model sees
    "this is a slice, not the whole body" instead of silently believing
    a 200-line method is only 40 lines long.
    """
    if not file_lines or kind in _SNIPPET_SKIP_KINDS:
        return None
    if not line_start or line_start < 1:
        return None
    # line_end may be missing on some extractor paths; fall back to a
    # short window starting at line_start so we still capture something
    # useful for the model.
    if not line_end or line_end < line_start:
        line_end = line_start + _SNIPPET_MAX_LINES - 1
    # Convert 1-indexed inclusive lines to 0-indexed slice bounds.
    start_idx = line_start - 1
    if start_idx >= len(file_lines):
        return None
    end_idx = min(line_end, len(file_lines))
    truncated = (end_idx - start_idx) > _SNIPPET_MAX_LINES
    if truncated:
        end_idx = start_idx + _SNIPPET_MAX_LINES
    body = "\n".join(file_lines[start_idx:end_idx])
    if not body.strip():
        return None
    if truncated:
        body += f"\n… (truncated at {_SNIPPET_MAX_LINES} lines; full range {line_start}-{line_end} — read_file for more)"
    return body


def _xlog():
    from observability.logging import get_logger  # noqa: PLC0415 - lazy, mirrors atlas.db
    return get_logger("squadcode.atlas.extract")


def route_resolver_on() -> bool:
    """atlas-route-resolver (default on): endpoints come from the repo-level
    resolver (atlas.routes) instead of per-file regexes. off = legacy behaviour."""
    return True


def _is_legacy_route_spec(rel_path: str, spec: dict) -> bool:
    """Per-file endpoint/route specs the resolver supersedes. Angular client-side
    route tables (TS kind='route') are NOT HTTP producers and stay."""
    kind = spec.get("kind")
    if kind == "endpoint":
        return True
    return kind == "route" and rel_path.lower().endswith(".py")


def _route_display_path(r: "_routes.Route") -> str:
    # .NET routes keep the historic slash-less form ('GET api/x'); every other
    # stack is stored rooted ('GET /api/x'). Readers normalise both.
    if r.stack == "csharp":
        return r.path.strip().lstrip("~").strip("/")
    return _routes._slash(r.path)


def _route_pass(
    *,
    tenant_id: str,
    workspace_id: str,
    project_id: str,
    repo_name: str,
    route_src: dict,
    legacy_attrs: dict,
    pass_start: Any,
    complete: bool,
    link_src: Optional[dict] = None,
    links_complete: bool = False,
) -> dict:
    """Resolve the repo's complete route table and upsert one endpoint node per
    route; when the pass is complete, prune endpoint rows it did not refresh."""
    stats = {"routes": 0, "upserted": 0, "failed": 0, "pruned": 0, "ok": False}
    try:
        routes = _routes.resolve_repo(route_src)
    except Exception as e:  # noqa: BLE001 - resolver bug must never fail the index pass
        _xlog().warning("atlas_routes_resolver_crashed", error=f"{type(e).__name__}: {str(e)[:160]}")
        return stats
    stats["routes"] = len(routes)
    data_access = _endpoint_links(routes, link_src, links_complete, stats)
    # Deep attrs (auth/response/request/dead) still come from the per-file C#
    # extractor; compute them for route files this pass did not re-extract.
    for rel in {r.file for r in routes if r.stack == "csharp"}:
        if any(k[0] == rel for k in legacy_attrs):
            continue
        try:
            for spec in csharp.extract(rel, route_src.get(rel, "")):
                if spec.get("kind") == "endpoint":
                    a = spec.get("attrs") or {}
                    legacy_attrs[(rel, a.get("handler") or "", a.get("method") or "")] = a
        except Exception as e:  # noqa: BLE001
            _xlog().debug("atlas_routes_deep_attrs_failed", file=rel, error=str(e)[:120])
            continue
    lines_cache: dict[str, list[str]] = {}
    for ri, r in enumerate(routes):
        path = _route_display_path(r)
        method = r.method.upper()
        deep = legacy_attrs.get((r.file, r.handler, method)) or {}
        attrs = {k: v for k, v in deep.items() if k not in ("path", "raw_path", "method", "handler")}
        attrs.update({
            "method": method, "path": path, "raw_path": r.path, "handler": r.handler,
            "controller": r.owner, "framework": r.style, "stack": r.stack,
            "resolver": "atlas.routes/1",
        })
        if data_access is not None:
            attrs["data_access"] = data_access[ri]
        if r.file not in lines_cache:
            src = route_src.get(r.file)
            lines_cache[r.file] = src.splitlines() if isinstance(src, str) else []
        try:
            upsert_node(
                tenant_id,
                workspace_id=workspace_id,
                project_id=project_id,
                repo_name=repo_name,
                kind="endpoint",
                name=f"{method} {path}".strip(),
                file_path=r.file,
                line_start=r.line,
                line_end=None,
                signature=f"{method} {path} -> {r.handler or '?'}"[:500],
                attrs=attrs,
                body_snippet=_capture_snippet(lines_cache[r.file], "endpoint", r.line, None),
            )
            stats["upserted"] += 1
        except Exception as e:  # noqa: BLE001
            stats["failed"] += 1
            _xlog().warning("atlas_routes_upsert_failed", file=r.file, route=f"{method} {path}",
                            error=f"{type(e).__name__}: {str(e)[:120]}")
    stats["ok"] = stats["failed"] == 0
    if complete and stats["ok"] and pass_start is not None:
        try:
            stats["pruned"] = delete_stale_endpoints_after_pass(
                tenant_id, workspace_id=workspace_id, project_id=project_id,
                repo_name=repo_name, before=pass_start)
        except Exception as e:  # noqa: BLE001
            _xlog().warning("atlas_routes_prune_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
    return stats


def _link_src(link_files: Optional[Iterable[tuple[str, str]]], route_src: dict) -> Optional[dict]:
    if link_files is None:
        return None
    src = dict(link_files)
    for k, v in route_src.items():
        src.setdefault(k, v)
    return src


def _endpoint_links(routes: list, link_src: Optional[dict], complete: bool, stats: dict) -> Optional[list]:
    """Endpoint -> table linkage.
    Returns one attrs['data_access'] dict per route, or None when disabled / no
    source. Never fails the route pass."""
    from ..links import links_enabled, resolve_links  # noqa: PLC0415
    if not routes or not link_src or not links_enabled():
        return None
    t0 = time.time()
    try:
        els = resolve_links(link_src, routes)
    except Exception as e:  # noqa: BLE001 - analyser bug must never fail the index pass
        _xlog().warning("atlas_links_crashed", error=f"{type(e).__name__}: {str(e)[:160]}")
        return None
    out = []
    counts = {"resolved": 0, "unresolved": 0, "none": 0}
    for el in els:
        d = el.to_attrs()
        if not complete:
            d["source_complete"] = False
        counts[el.status] = counts.get(el.status, 0) + 1
        out.append(d)
    stats["links"] = counts
    stats["links_ms"] = int((time.time() - t0) * 1000)
    return out


def _summary_concurrency() -> int:
    """SQ_ATLAS_SUMMARY_CONCURRENCY (default 6, 1 = the old serial pass, max 32)."""
    try:
        return max(1, min(32, int(os.getenv("SQ_ATLAS_SUMMARY_CONCURRENCY", "6") or 6)))
    except ValueError:
        _xlog().warning("atlas_summary_concurrency_invalid")
        return 6


def _file_specs(rel_path: str, text: str) -> list:
    specs = list(_extract_one(rel_path, text))
    # Phase 1C (2026-05-13): one 'file' node per source file (the universal anchor for
    # semantic search over filenames + first-line summaries) + env_var / config keys.
    specs.extend(_emit_file_node(rel_path, text))
    specs.extend(_emit_env_vars(rel_path, text))
    specs.extend(_emit_config_keys(rel_path, text))
    return [_s for _s in specs if not _is_legacy_route_spec(rel_path, _s)]   # the resolver owns routes


def _upsert_spec(ids: dict, rel_path: str, spec: dict, file_lines: list) -> bool:
    """One node upsert (on a fresh node: one LLM summary + embed). Never raises."""
    try:
        upsert_node(
            ids["tenant_id"], workspace_id=ids["workspace_id"], project_id=ids["project_id"],
            repo_name=ids["repo_name"], kind=spec["kind"], name=spec["name"], file_path=rel_path,
            line_start=spec.get("line_start"), line_end=spec.get("line_end"),
            signature=spec.get("signature"), attrs=spec.get("attrs") or {},
            body_snippet=_capture_snippet(file_lines, spec.get("kind", ""),
                                          spec.get("line_start"), spec.get("line_end")),
        )
        return True
    except Exception as e:  # noqa: BLE001
        # Per-row failure — keep going. Surface for observability.
        print(f"[atlas.extract] upsert failed {rel_path}#{spec.get('name','?')}: "
              f"{type(e).__name__}: {str(e)[:120]}", flush=True)
        return False


def _extract_files(files_list: list, fully_indexed: list, *, ids: dict, ev: Any,
                   every: int, secs: int, start: float, base_total: int) -> int:
    """The per-file atlas pass; returns the number of nodes upserted.

    2026-12-22 (live pytest #14853 trial): the upserts ran one after another — every
    fresh symbol is an LLM summary + embed, so pytest's 312 files / ~2700 summaries
    took 42 min inside ONE run_indexing job (the watchdog then read that running job
    as a wedge, and planning ran on a half-built atlas). They now run on a bounded
    thread pool (SQ_ATLAS_SUMMARY_CONCURRENCY, default 6; each task carries the
    caller's contextvars — billing + tenant scope). Per-file bookkeeping is unchanged:
    a file is prune-eligible only when every one of its specs upserted cleanly, the
    progress event fires every EVERY files or SECS seconds, and a big file
    heartbeats repo_status while its symbols are still running.
    """
    import contextvars  # noqa: PLC0415
    from collections import deque  # noqa: PLC0415
    from concurrent.futures import Future, ThreadPoolExecutor, wait  # noqa: PLC0415

    project_id, repo_name, n_files = ids["project_id"], ids["repo_name"], len(files_list)
    workers = _summary_concurrency()
    pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="atlas-sum") if workers > 1 else None
    st = {"added": 0, "last_event": start}
    window: deque = deque()

    def _submit(rel_path: str, spec: dict, lines: list) -> Future:
        if pool is not None:
            return pool.submit(contextvars.copy_context().run, _upsert_spec, ids, rel_path, spec, lines)
        f: Future = Future()
        f.set_result(_upsert_spec(ids, rel_path, spec, lines))
        return f

    def _heartbeat(msg: str) -> None:
        try:
            from workspace.status import update_repo_progress as _urp
            _urp(project_id, repo_name, 95, msg)
        except Exception as _hb_err:  # noqa: BLE001
            _xlog().warning("atlas_heartbeat_failed", error=type(_hb_err).__name__)

    def _finish(idx: int, rel_path: str, futs: list) -> None:
        pending, ok_all = set(futs), True
        while pending:
            # 2026-10-29: heartbeat INSIDE a file too — one big file (1000+ symbols)
            # ran past the 40-min stuck-indexing watchdog with no heartbeat.
            done, pending = wait(pending, timeout=max(1, secs))
            for f in done:
                ok = bool(f.result())
                st["added"] += int(ok)
                ok_all = ok_all and ok
            if pending:
                _heartbeat(f"Extracting atlas {idx + 1}/{n_files} "
                           f"({len(futs) - len(pending)}/{len(futs)} symbols)")
        # Only a file that was extracted AND fully upserted this pass is safe to prune
        # ghosts for — a partially-upserted file is excluded (no data loss).
        if ok_all and futs:
            fully_indexed.append(rel_path)
        now = time.time()
        hit_count, hit_time = (idx + 1) % every == 0, (now - st["last_event"]) >= secs
        if ev and (hit_count or hit_time):
            st["last_event"] = now
            nodes = base_total + st["added"]
            ev(project_id, "atlas.progress", repo_name=repo_name,
               message=f"Extracted {nodes} nodes from {idx + 1}/{n_files} files",
               details={"processed": idx + 1, "total": n_files, "nodes_so_far": nodes,
                        "duration_ms": int((now - start) * 1000),
                        "trigger": "count" if hit_count else "time"})
            # Heartbeat repo_status.updated_at to keep the watchdog calm.
            try:
                from workspace.status import update_repo_progress as _urp
                _urp(project_id, repo_name, 95, f"Extracting atlas {idx + 1}/{n_files}")
            except Exception:
                pass

    try:
        for idx, (rel_path, text) in enumerate(files_list):
            try:
                specs = _file_specs(rel_path, text)
            except Exception as e:  # noqa: BLE001
                print(f"[atlas.extract] {rel_path}: extractor crashed: {type(e).__name__}: {str(e)[:160]}",
                      flush=True)
                continue
            lines = text.splitlines() if isinstance(text, str) else []   # split once per file
            window.append((idx, rel_path, [_submit(rel_path, s, lines) for s in specs]))
            while window and (len(window) > workers or sum(len(w[2]) for w in window) > workers * 8):
                _finish(*window.popleft())
        while window:
            _finish(*window.popleft())
    finally:
        if pool is not None:
            pool.shutdown(wait=True)
    return st["added"]


def extract_for_repo(
    *,
    tenant_id: str,
    workspace_id: str,
    project_id: str,
    repo_name: str,
    files: Iterable[tuple[str, str]],
    route_files: Optional[Iterable[tuple[str, str]]] = None,
    routes_complete: bool = False,
    removed_files: Optional[Iterable[str]] = None,
    link_files: Optional[Iterable[tuple[str, str]]] = None,
    links_complete: bool = False,
) -> int:
    """Run extractors over every file in a repo and upsert atlas nodes.

    `files` is the same `(rel_path, text)` shape produced by
    indexer/scanner.py:index_repo so we can plug in there with no
    re-read of the workspace.

    Returns the count of nodes upserted. Errors per-file are logged
    and skipped; one bad file never fails the whole pass.

    Route resolver: `route_files` is the
    repo's COMPLETE set of route-candidate files (the scanner walks the clone, so
    a delta pass still sees every controller/urls module/router). Endpoints are
    resolved repo-wide from it; with `routes_complete=True` stale endpoint rows
    are pruned. `removed_files` (deleted in git / no longer indexable) have all
    their atlas rows removed.
    """
    if not tenant_id or not workspace_id or not project_id:
        # Defensive — index_repo always has these, but never trust callers.
        print(
            "[atlas.extract] missing tenant/workspace/project — refusing",
            flush=True,
        )
        return 0

    # Live-tail heartbeat. Atlas extraction is the second long-running
    # silent phase (after vectors); on a 1746-file C# repo with LLM
    # description generation it runs 15-30 min.
    #
    # 2026-05-24 tune: default progress interval dropped from 200 to 50
    # (4× more events on the same run, ~35 events for 1746 files instead
    # of 8) AND time-based heartbeat added (fires every
    # SQ_ATLAS_PROGRESS_SECS even if file_count threshold not yet hit).
    # Why both:
    #   - File-count alone: a single heavy file (LLM description for a
    #     large class) can take 30-90s. Between file 50 and file 100,
    #     dashboard goes silent for that whole window even though the
    #     run is healthy. Founder observed "is it stuck?" after 14 min
    #     of no events during the post-deploy run.
    #   - Time-based alone: bursty file walks (200 files in 5s) would
    #     spam events. The combination is cheap (1 DB insert per fire)
    #     and never goes silent for more than ~SQ_ATLAS_PROGRESS_SECS.
    try:
        from workspace.index_events import emit as _ev
    except Exception:
        _ev = None
    files_list = list(files)
    _atlas_total = len(files_list)
    _atlas_every = int(os.getenv("SQ_ATLAS_PROGRESS_EVERY", "50") or 50)
    _atlas_secs = int(os.getenv("SQ_ATLAS_PROGRESS_SECS", "20") or 20)
    _atlas_start = time.time()
    if _ev:
        _ev(project_id, "atlas.start", repo_name=repo_name,
            message=f"Extracting atlas nodes from {_atlas_total} files",
            details={"total": _atlas_total})

    # ── Ghost-node delta-delete setup (2026-08-11 line audit, Subsystem 2 #1)
    # Capture a DB-side pass-start timestamp. After the loop we prune rows for
    # FULLY re-indexed files whose indexed_at predates it — the line-shifted
    # ghosts (conflict key includes line_start → a moved symbol orphans its old
    # row) + removed symbols. Best-effort: no timestamp → skip pruning entirely.
    _pass_start = None
    try:
        with tenant_cursor(tenant_id) as _pc:
            _pc.execute("SELECT NOW() AS t")
            _prow = _pc.fetchone()
            _pass_start = (_prow["t"] if isinstance(_prow, dict)
                           else (_prow[0] if _prow else None))
    except Exception:
        _pass_start = None
    _fully_indexed: list[str] = []
    _resolver = True
    _legacy_ep_attrs: dict = {}

    if removed_files:
        try:
            _rm = delete_nodes_for_files(
                tenant_id, workspace_id=workspace_id, project_id=project_id,
                repo_name=repo_name, file_paths=list(removed_files))
            if _rm:
                _xlog().info("atlas_removed_file_nodes", nodes=_rm, repo=repo_name)
        except Exception as e:  # noqa: BLE001
            _xlog().warning("atlas_removed_files_cleanup_failed", error=f"{type(e).__name__}: {str(e)[:160]}")

    # ── Repo-level route pass (2026-10-22 atlas accuracy) ───────────────────
    # Runs FIRST: routes are cheap (regex + one upsert each) and are what
    # grounding/contracts read, so they land before the long per-file pass
    # (LLM summaries) finishes. Endpoints upserted here carry indexed_at >=
    # pass start, so the per-file ghost prune below never removes them.
    _keep_kinds: tuple = ()
    _route_upserts = 0
    if _resolver:
        _route_src = dict(route_files) if route_files is not None else {}
        for _rp, _txt in files_list:
            _route_src.setdefault(_rp, _txt)
        _rs = _route_pass(
            tenant_id=tenant_id, workspace_id=workspace_id, project_id=project_id,
            repo_name=repo_name, route_src=_route_src, legacy_attrs=_legacy_ep_attrs,
            pass_start=_pass_start, complete=bool(routes_complete and route_files is not None),
            link_src=_link_src(link_files, _route_src), links_complete=links_complete,
        )
        _route_upserts = _rs["upserted"]
        if not _rs["ok"]:
            _keep_kinds = ("endpoint",)   # failed/partial route pass: never prune endpoints
        _xlog().info("atlas_routes_pass", repo=repo_name, project_id=project_id, **_rs)
        if _ev:
            _ev(project_id, "atlas.routes", repo_name=repo_name,
                message=f"Resolved {_rs['routes']} HTTP routes ({_rs['pruned']} stale removed)",
                details=_rs)

    total = _route_upserts + _extract_files(
        files_list, _fully_indexed,
        ids={"tenant_id": tenant_id, "workspace_id": workspace_id, "project_id": project_id,
             "repo_name": repo_name},
        ev=_ev, every=_atlas_every, secs=_atlas_secs, start=_atlas_start, base_total=_route_upserts)

    # ── Ghost-node delta-delete (2026-08-11 line audit, Subsystem 2 #1) ──────
    # Every current symbol has now been re-upserted (indexed_at bumped to
    # NOW()); prune the line-shifted ghosts + removed symbols. Scoped to files
    # FULLY re-indexed this pass — a crashed/partial file is excluded, so a bad
    # pass prunes nothing. Best-effort: a prune failure never fails the reindex.
    if _pass_start is not None and _fully_indexed:
        try:
            _pruned = delete_stale_nodes_after_pass(
                tenant_id,
                workspace_id=workspace_id,
                project_id=project_id,
                file_paths=_fully_indexed,
                before=_pass_start,
                keep_kinds=_keep_kinds,
            )
            if _pruned:
                print(
                    f"[atlas.extract] pruned {_pruned} stale/ghost nodes "
                    f"across {len(_fully_indexed)} files",
                    flush=True,
                )
                if _ev:
                    _ev(project_id, "atlas.ghost_prune", repo_name=repo_name,
                        message=f"Pruned {_pruned} stale/ghost atlas nodes",
                        details={"pruned": _pruned,
                                 "files": len(_fully_indexed)})
        except Exception as e:  # noqa: BLE001
            print(
                f"[atlas.extract] ghost-prune failed: "
                f"{type(e).__name__}: {str(e)[:160]}",
                flush=True,
            )

    # Final completion event so the dashboard transitions from
    # "indexing" to "ready" without depending on the caller logging
    # atlas.complete. Caller still logs the outer atlas.complete with
    # the node total — this is the extractor's own done-signal.
    if _ev:
        _total_elapsed = time.time() - _atlas_start
        _ev(project_id, "atlas.extract_done", repo_name=repo_name,
            message=f"Extracted {total} nodes from {_atlas_total} files "
                    f"in {int(_total_elapsed)}s",
            details={"total_files": _atlas_total, "nodes": total,
                     "duration_ms": int(_total_elapsed * 1000)})
    return total


def _extract_one(rel_path: str, text: str) -> Iterable[dict[str, Any]]:
    """Pick an extractor by file extension. Unknown extensions = no-op."""
    p = rel_path.lower()
    if p.endswith(".py"):
        yield from python.extract(rel_path, text)
        return
    if p.endswith(".cs"):
        yield from csharp.extract(rel_path, text)
        return
    # Phase 8: TypeScript / JavaScript / Angular / NestJS / Express.
    # Excludes .d.ts type-definition files (no executable code, just
    # types) and minified .min.js bundles (not source).
    if p.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs")):
        if p.endswith(".d.ts") or ".min." in p:
            return
        yield from typescript.extract(rel_path, text)
        return
    # Other languages (Go/Java/Rust/etc.) skipped — extractors land
    # later. Until then their files just don't show up in atlas.
    return


# ── Phase 1C extractors (cross-language) ─────────────────────────────────


_ENV_VAR_PATTERNS = [
    # Python
    re.compile(r"""\bos\.getenv\(\s*['"]([A-Z][A-Z0-9_]+)['"]"""),
    re.compile(r"""\bos\.environ\[\s*['"]([A-Z][A-Z0-9_]+)['"]\s*\]"""),
    re.compile(r"""\bos\.environ\.get\(\s*['"]([A-Z][A-Z0-9_]+)['"]"""),
    # JS/TS
    re.compile(r"""\bprocess\.env\.([A-Z][A-Z0-9_]+)\b"""),
    re.compile(r"""\bprocess\.env\[\s*['"]([A-Z][A-Z0-9_]+)['"]\s*\]"""),
    # C# / .NET
    re.compile(
        r"""\bEnvironment\.GetEnvironmentVariable\(\s*"([A-Z][A-Z0-9_]+)"""
    ),
    re.compile(
        r"""\bConfiguration\[\s*"([A-Z][A-Z0-9_]+)"\s*\]"""
    ),
    # Shell / dotenv format (only in *.env.example so we never read real .env)
    re.compile(r"""^([A-Z][A-Z0-9_]+)=""", re.MULTILINE),
]


def _emit_env_vars(rel_path: str, text: str) -> Iterable[dict[str, Any]]:
    """Find environment-variable reads. Emit one `env_var` node per
    distinct name per file (multiple reads of FOO in one file = one
    node — the file_path + name uniquely keys it via the upsert
    conflict clause).

    Skips actual .env files (we never want to even READ them — by the
    time we're here the read already happened, but still defensive
    skip), keeps .env.example (which is the documented surface)."""
    p = rel_path.lower()
    base = p.rsplit("/", 1)[-1]
    # Don't index real env files. .env.example / .env.sample are OK.
    if base in (".env", ".env.local", ".env.production", ".env.development"):
        return
    seen: set[str] = set()
    for pat in _ENV_VAR_PATTERNS:
        for m in pat.finditer(text):
            name = m.group(1)
            if name in seen or len(name) < 2 or len(name) > 80:
                continue
            seen.add(name)
            # Compute line number from match position.
            line = text.count("\n", 0, m.start()) + 1
            yield {
                "kind": "env_var",
                "name": name,
                "line_start": line,
                "line_end": line,
                "signature": (m.group(0) or "")[:120],
                "attrs": {"source": "code"},
            }


_CONFIG_FILE_PATTERNS = (
    "appsettings.json", "appsettings.development.json",
    "appsettings.production.json", "appsettings.staging.json",
    "package.json", "pyproject.toml", "setup.cfg",
    "tsconfig.json", "tsconfig.app.json", "angular.json",
    "config.json", "next.config.js", "next.config.mjs",
    "vite.config.js", "vite.config.ts",
    "vue.config.js", "nuxt.config.js", "nuxt.config.ts",
    "django/settings.py", "settings.py",
)


def _emit_config_keys(rel_path: str, text: str) -> Iterable[dict[str, Any]]:
    """For known config files, emit one `config` node per top-level key.
    Best-effort JSON parsing; non-JSON config files emit a single
    file-summary config node so the file is at least represented.
    """
    p = rel_path.lower().replace("\\", "/")
    base = p.rsplit("/", 1)[-1]
    is_config = (
        base in _CONFIG_FILE_PATTERNS
        or any(p.endswith(suf) for suf in (
            "/appsettings.json", "/appsettings.development.json",
            "/appsettings.production.json", "/appsettings.staging.json",
        ))
    )
    if not is_config:
        return

    # JSON config files: emit one config node per top-level key.
    if base.endswith(".json"):
        try:
            import json as _json
            data = _json.loads(text)
        except Exception:
            data = None
        if isinstance(data, dict):
            for k, v in data.items():
                if not isinstance(k, str) or len(k) > 120:
                    continue
                preview = ""
                try:
                    if isinstance(v, (dict, list)):
                        preview = _json.dumps(v)[:200]
                    else:
                        preview = str(v)[:200]
                except Exception:
                    pass
                yield {
                    "kind": "config",
                    "name": k,
                    "line_start": 1,
                    "line_end": 1,
                    "signature": f"{base}.{k} = {preview}",
                    "attrs": {"file": base, "json_type": type(v).__name__},
                }
            return

    # Non-JSON config files: one file-level config node.
    yield {
        "kind": "config",
        "name": base,
        "line_start": 1,
        "line_end": min(text.count("\n") + 1, 5000),
        "signature": text[:200].replace("\n", " "),
        "attrs": {"file": base, "json_type": "raw"},
    }


def _emit_file_node(rel_path: str, text: str) -> Iterable[dict[str, Any]]:
    """One `file` node per indexed source file. Acts as the anchor for
    semantic search over filenames + a short content preview, and as
    the destination for `imports` and `frontend_calls_endpoint` edges.

    attrs.imports     — list of module strings the file imports.
                        Cross-language regex scan (Python from/import,
                        TS/JS import/require, C# using).
    attrs.http_calls  — list of {method, url} for frontend HTTP calls
                        (fetch/axios/HttpClient/gql). Empty for backend.
    """
    base = rel_path.rsplit("/", 1)[-1].lower()
    # Skip noise files — generated, lockfiles, minified.
    if base in ("package-lock.json", "yarn.lock", "pnpm-lock.yaml"):
        return
    preview = text[:280].replace("\r", " ").replace("\n", " ").strip()
    line_count = text.count("\n") + 1
    imports = _scan_imports(rel_path, text)
    http_calls = _scan_http_calls(rel_path, text)
    yield {
        "kind": "file",
        "name": rel_path,
        "line_start": 1,
        "line_end": line_count,
        "signature": preview[:200],
        "attrs": {
            "size_bytes": len(text),
            "lines":      line_count,
            "imports":    imports,
            "http_calls": http_calls,
        },
    }


# ── Cross-language import + HTTP-call scanners ───────────────────────────


_IMPORT_PATTERNS = (
    # Python
    re.compile(r"^\s*from\s+([\w\.]+)\s+import\b", re.MULTILINE),
    re.compile(r"^\s*import\s+([\w\.]+)", re.MULTILINE),
    # TS/JS
    re.compile(r"""^\s*import\s+[^'"]*['"]([^'"]+)['"]""", re.MULTILINE),
    re.compile(r"""\brequire\(\s*['"]([^'"]+)['"]\s*\)"""),
    # C#
    re.compile(r"^\s*using\s+([\w\.]+)\s*;", re.MULTILINE),
)


def _scan_imports(rel_path: str, text: str) -> list[str]:
    if len(text) > 500_000:  # huge files = skip; >500KB is generated
        return []
    found: list[str] = []
    seen: set[str] = set()
    for pat in _IMPORT_PATTERNS:
        for m in pat.finditer(text):
            s = (m.group(1) or "").strip()
            if not s or len(s) > 200 or s in seen:
                continue
            seen.add(s)
            found.append(s)
            if len(found) >= 60:  # cap to keep attrs_json small
                return found
    return found


# Frontend HTTP-call patterns. Each captures (method, url) tuples
# (or a single url group which defaults to GET).
#
# Phase 8b (2026-05-17) expansion:
# Acme investigation showed Atlas built 23,827 nodes but 0
# `frontend_calls_endpoint` links because the original 6 patterns
# required the literal identifier `http` (e.g. `this.http.get`).
# Real-world Angular wraps `HttpClient` in injected services
# (`this.userService.getUsers()`, `this.apiService.post(...)`), so
# the patterns matched almost nothing. Added:
#   - Pattern 7: generic member-method call with HTTP-verb name,
#     URL must start with "/" to suppress noise
#   - Pattern 8: standalone API-path-literal scan (catches strings
#     used via service indirection — `this.userService.login()` →
#     internally `http.post('/api/login')` somewhere else)
# Both emit `method = "ANY"` when the verb can't be determined; the
# linker drops its method-strictness when method is ANY.
_HTTP_CALL_PATTERNS = (
    # 1. fetch('/api/foo', { method: 'POST' }) — explicit method
    re.compile(
        r"""\bfetch\(\s*['"`]([^'"`]+)['"`]\s*,?\s*\{[^{}]*?method\s*:\s*['"]([A-Z]+)['"]"""
    ),
    # 2. fetch('/api/foo') — defaults to GET
    re.compile(r"""\bfetch\(\s*['"`]([^'"`]+)['"`]\s*\)"""),
    # 3. axios.get('/api/foo') / .post / .put / .delete / .patch
    re.compile(
        r"""\baxios\.(get|post|put|delete|patch)\s*\(\s*['"`]([^'"`]+)['"`]""",
        re.IGNORECASE,
    ),
    # 4. axios({ method: 'POST', url: '/api/foo' })
    re.compile(
        r"""\baxios\(\s*\{[^{}]*?method\s*:\s*['"]([A-Z]+)['"][^{}]*?url\s*:\s*['"`]([^'"`]+)['"`]""",
        re.IGNORECASE,
    ),
    # 5. Angular HttpClient with explicit `http` identifier:
    #    this.http.get<T>('/api/foo') / this.http.post('...')
    re.compile(
        r"""\bhttp\.(get|post|put|delete|patch)\s*<[^>]*>?\s*\(\s*['"`]([^'"`]+)['"`]""",
        re.IGNORECASE,
    ),
    # 6. Plain method-first on `.http.` member: .http.post('/api/...
    re.compile(
        r"""\.http\.(get|post|put|delete|patch)\(\s*['"`]([^'"`]+)['"`]""",
        re.IGNORECASE,
    ),
    # 7. GENERIC member-method with HTTP verb name on ANY identifier:
    #    this.httpClient.get('/x'), this.apiService.post('/x'),
    #    this.api.delete('/x'), service.put('/x').
    #    URL MUST start with "/" to suppress false positives like
    #    arr.get(0) or map.get('key'). Word boundary on verb keeps
    #    "register"/"post"/"patch" inside identifiers out.
    re.compile(
        r"""(?:this|self|_?[a-zA-Z][\w$]*)\s*\.\s*[a-zA-Z_][\w$]*\s*\.\s*(get|post|put|delete|patch)\s*<[^>]*>?\s*\(\s*['"`](/[^'"`?#\s]{2,300})['"`]""",
        re.IGNORECASE,
    ),
)


# 8. STANDALONE API-path-literal scan. Catches URLs used through
# service indirection (component calls userService.login() → service
# internally calls http.post('/api/auth/login') in a different file).
# Captures common API path prefixes; matches anywhere in source.
# method is unknown → "ANY".
_API_PATH_LITERAL = re.compile(
    r"""['"`](/(?:api|v\d+|auth|oauth|graphql|webhook|webhooks|internal|admin/api|rest|public/api)/[a-zA-Z0-9_\-./{}:?=&]{0,300}?)['"`]"""
)


def _scan_http_calls(rel_path: str, text: str) -> list[dict[str, str]]:
    p = rel_path.lower()
    if not p.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs", ".vue", ".svelte")):
        return []
    if len(text) > 500_000:
        return []
    out: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    _HTTP_VERBS = ("GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS")

    def _add(method: str, url: str) -> bool:
        """Add a (method, url) pair if unseen + URL valid. Returns
        False when the output cap is reached so callers can break."""
        method = (method or "ANY").upper()
        if not url or len(url) > 300:
            return True
        key = (method, url)
        if key in seen:
            return True
        seen.add(key)
        out.append({"method": method, "url": url})
        return len(out) < 80

    # Patterns 1-7: explicit HTTP-client call shapes (high precision).
    for pat in _HTTP_CALL_PATTERNS:
        for m in pat.finditer(text):
            groups = m.groups()
            if len(groups) == 1:
                method, url = "GET", groups[0]
            elif groups[0] and groups[0].isupper() and groups[0] in _HTTP_VERBS:
                method, url = groups[0], groups[1]
            elif groups[1] and groups[1].isupper() and groups[1] in _HTTP_VERBS:
                # axios({method, url}) pattern — swap
                method, url = groups[1], groups[0]
            else:
                method, url = (groups[0] or "GET").upper(), groups[-1]
            if not _add(method, url):
                return out

    # Pattern 8: API-path-literal fallback (lower precision, method=ANY).
    # Only adds value when the explicit patterns missed — duplicates
    # are filtered by the (method, url) key + the all-method 'ANY'
    # won't dedupe against an existing 'GET' so the linker may pick
    # either. That's intentional: better to have both candidates and
    # let the linker prefer the explicit one.
    for m in _API_PATH_LITERAL.finditer(text):
        url = m.group(1)
        # Drop trailing punctuation that crept in from the literal:
        # quote stripping is already handled by the regex but template
        # interpolation can leave a trailing `${`. Cut at first `${`.
        if "${" in url:
            url = url.split("${", 1)[0].rstrip("/")
        if not _add("ANY", url):
            return out
    return out


__all__ = ["extract_for_repo"]
