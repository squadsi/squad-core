"""v2/graph_store.py — the code graph (graphify), built at index time (2026-10-29).

Before: the graph was built LAZILY on a discovery turn, inside the repo clone's
.git/, and only for repos ALREADY cloned in the agent container. Clones live in
each container's own ephemeral filesystem (WORKSPACES_PATH unset →
./data/workspaces, wiped every deploy, never shared agent↔worker), so the agent
almost never had one: 0 graphify log lines in 14 days, 0 graph caches on disk.
The graph was dead and nothing said so.

Now the WORKER builds the graph right after an index pass — on the clone it
just indexed, at the exact commit the atlas now holds — and stores it on the
shared, persistent /workspaces volume:

    $SQ_GRAPH_STORE_DIR/<project_id>/<repo>/graph.json   (+ graph.sha, cache/)

graphify's per-file AST cache is kept next to it, so a merge rebuilds only the
changed files. Discovery reads the stored graphs directly (no clone needed). A
sweep (job_queue/brain_sweeps.graph_sweep) rebuilds any repo whose stored graph
SHA differs from the indexed SHA, so every merged PR ends with a fresh graph.

Guards (the 10-28 outage was memory thrash): one build at a time fleet-wide
(system_locks), `--max-workers 1`, nice 15, MemAvailable ≥ SQ_GRAPH_MIN_MEM_MB,
≤ SQ_GRAPH_MAX_FILES code files, hard timeout. Never raises.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess  # noqa: S404 — fixed argv, no shell, bounded timeout
import time
from pathlib import Path
from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.graph_store")
_SAFE = re.compile(r"[^A-Za-z0-9_.-]+")
_CODE_EXTS = (".py", ".ts", ".tsx", ".js", ".jsx", ".cs", ".java", ".go", ".rb", ".php", ".kt", ".swift", ".rs")
LOCK = "graph_build"


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)) or default)
    except ValueError:
        _log.warning("graph_store_env_invalid", var=name)
        return default


def enabled() -> bool:
    return True


def root() -> str:
    return os.getenv("SQ_GRAPH_STORE_DIR", "/workspaces/.sq-graphs") or "/workspaces/.sq-graphs"


def repo_dir(project_id: str, repo_name: str) -> str:
    return os.path.join(root(), _SAFE.sub("_", project_id or "_"), _SAFE.sub("_", repo_name or "_"))


def graph_path(project_id: str, repo_name: str) -> str:
    return os.path.join(repo_dir(project_id, repo_name), "graph.json")


def stored_sha(project_id: str, repo_name: str) -> str:
    try:
        with open(os.path.join(repo_dir(project_id, repo_name), "graph.sha"), encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError as e:
        _log.debug("graph_store_no_sha", repo=repo_name, error=type(e).__name__)
        return ""


def skipped_sha(project_id: str, repo_name: str) -> tuple[str, str]:
    """(sha, reason) of a deliberate skip (too big / memory cap) or ('', '')."""
    try:
        with open(os.path.join(repo_dir(project_id, repo_name), "graph.skip"), encoding="utf-8") as fh:
            sha, _, reason = fh.read().strip().partition(" ")
            return sha, reason
    except OSError as e:
        _log.debug("graph_store_no_skip_marker", repo=repo_name, error=type(e).__name__)
        return "", ""


def _mark_skip(project_id: str, repo_name: str, sha: str, reason: str) -> None:
    try:
        d = repo_dir(project_id, repo_name)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "graph.skip"), "w", encoding="utf-8") as fh:
            fh.write(f"{sha or ''} {reason}")
    except OSError as e:
        _log.debug("graph_store_skip_mark_failed", repo=repo_name, error=type(e).__name__)


def info(project_id: str, repo_name: str) -> dict:
    """{exists, sha, built_at, bytes, skipped} for Ops/health. Never raises."""
    gp = graph_path(project_id, repo_name)
    sk_sha, sk_reason = skipped_sha(project_id, repo_name)
    try:
        st = os.stat(gp)
        return {"exists": True, "sha": stored_sha(project_id, repo_name),
                "built_at": st.st_mtime, "bytes": st.st_size, "skipped": sk_reason, "skipped_sha": sk_sha}
    except OSError as e:
        _log.debug("graph_store_no_graph", repo=repo_name, error=type(e).__name__)
        return {"exists": False, "sha": "", "built_at": None, "bytes": 0, "skipped": sk_reason,
                "skipped_sha": sk_sha}


def graphs_for(project_ids) -> list[str]:
    """Existing stored graph files for these projects (discovery reads these)."""
    out: list[str] = []
    for pid in project_ids or ():
        d = os.path.join(root(), _SAFE.sub("_", str(pid)))
        try:
            for name in sorted(os.listdir(d)):
                gp = os.path.join(d, name, "graph.json")
                if os.path.isfile(gp):
                    out.append(gp)
        except OSError as e:
            _log.debug("graph_store_no_project_dir", error=type(e).__name__)
            continue
    return out


def _mem_available_mb() -> int:
    """min(container cgroup headroom, host MemAvailable) in MB; -1 when unreadable.
    The worker has a hard mem_limit (4.6 GB) — a build that blows it OOM-kills the
    worker and every job in it, so the cgroup headroom is what matters."""
    vals: list[int] = []
    try:
        from v2.parallel_governor import available_memory_mb  # noqa: PLC0415
        v = available_memory_mb()
        if v is not None:
            vals.append(int(v))
    except Exception as e:  # noqa: BLE001
        _log.debug("graph_store_cgroup_mem_unreadable", error=type(e).__name__)
    try:
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    vals.append(int(line.split()[1]) // 1024)
                    break
    except (OSError, ValueError) as e:
        _log.debug("graph_store_meminfo_unreadable", error=type(e).__name__)
    return min(vals) if vals else -1


def _count_code_files(clone_path: str, cap: int) -> int:
    n = 0
    for dp, dns, fns in os.walk(clone_path):
        dns[:] = [d for d in dns if d not in {".git", "node_modules", "dist", "build", "bin", "obj", "vendor", "bower_components"}]
        n += sum(1 for f in fns if f.endswith(_CODE_EXTS))
        if n > cap:
            return n
    return n


def _release_lock() -> None:
    try:
        import db  # noqa: PLC0415
        from job_queue.cron_lock import _PROCESS_FP, cron_lock_name  # noqa: PLC0415
        with db.get_cursor() as cur:
            cur.execute("UPDATE system_locks SET renewed_at = NOW() - INTERVAL '1 day' "
                        "WHERE name = %s AND holder = %s", (cron_lock_name(LOCK), _PROCESS_FP))
    except Exception as e:  # noqa: BLE001
        _log.debug("graph_store_lock_release_failed", error=type(e).__name__)


def build(project_id: str, repo_name: str, clone_path, sha: str, *, tenant_id: str = "",
          ev=None, force: bool = False) -> dict:
    """Build/refresh the stored graph for one repo at `sha`. -> {status, ...}.
    status ∈ fresh | built | disabled | no_clone | too_big | low_mem | busy | failed."""
    from observability import brain_metrics as _bm  # noqa: PLC0415
    clone = str(clone_path or "")
    if not clone or not os.path.isdir(clone):
        return {"status": "no_clone"}
    if not force and sha and stored_sha(project_id, repo_name) == sha and os.path.isfile(graph_path(project_id, repo_name)):
        return {"status": "fresh", "sha": sha}
    max_files = _env_int("SQ_GRAPH_MAX_FILES", 6000)
    n_files = _count_code_files(clone, max_files)
    if n_files > max_files:
        _bm.hit("graph", "skip", tenant_id=tenant_id, ok=False, detail={"reason": "too_big", "files": n_files})
        _mark_skip(project_id, repo_name, sha, "too_big")
        return {"status": "too_big", "files": n_files}
    min_mem = _env_int("SQ_GRAPH_MIN_MEM_MB", 2500)
    mem = _mem_available_mb()
    if 0 <= mem < min_mem:
        _bm.hit("graph", "skip", tenant_id=tenant_id, ok=False, detail={"reason": "low_mem", "mem_mb": mem})
        return {"status": "low_mem", "mem_mb": mem}
    timeout = _env_int("SQ_GRAPH_BUILD_TIMEOUT_S", 900)
    from job_queue.cron_lock import try_acquire_cron_lock  # noqa: PLC0415
    if not try_acquire_cron_lock(LOCK, ttl_seconds=timeout + 60):
        return {"status": "busy"}
    t0 = time.monotonic()
    outdir = os.path.join(clone, "graphify-out")
    dest = repo_dir(project_id, repo_name)
    try:
        from v2.graphify_discovery import _exclude_graphify_artifacts  # noqa: PLC0415
        from workspace.child_env import scrubbed_run  # noqa: PLC0415
        _exclude_graphify_artifacts(clone)
        os.makedirs(dest, exist_ok=True)
        cache_src = os.path.join(dest, "cache")
        if os.path.isdir(cache_src):  # incremental: only changed files re-parse
            shutil.copytree(cache_src, os.path.join(outdir, "cache"), dirs_exist_ok=True)
        # Address-space cap in the CHILD (exec'd via a tiny python shim — no preexec_fn
        # in a threaded worker): a graph too big for the headroom dies with MemoryError
        # instead of OOM-killing the whole worker container (hard mem_limit).
        cap_mb = max(512, (mem if mem > 0 else min_mem) - 512)
        shim = ("import resource,os,sys;l=int(sys.argv[1])*1048576;"
                "resource.setrlimit(resource.RLIMIT_AS,(l,l));os.execvp(sys.argv[2],sys.argv[2:])")
        r = scrubbed_run(  # noqa: S603
            ["python3", "-c", shim, str(cap_mb), "nice", "-n", "15", "graphify", "extract", ".",
             "--code-only", "--max-workers", "1"],
            cwd=clone, capture_output=True, text=True, timeout=timeout)
        src = os.path.join(outdir, "graph.json")
        if not os.path.isfile(src) and "MemoryError" in (r.stderr or ""):
            _bm.hit("graph", "skip", tenant_id=tenant_id, ok=False, detail={"reason": "mem_cap", "cap_mb": cap_mb})
            _mark_skip(project_id, repo_name, sha, f"mem_cap_{cap_mb}mb")
            return {"status": "too_big", "reason": "mem_cap", "cap_mb": cap_mb}
        if not os.path.isfile(src):
            _log.warning("graph_store.build_no_graph", repo=repo_name, rc=r.returncode, err=(r.stderr or "")[-200:])
            _bm.hit("graph", "build", tenant_id=tenant_id, ok=False, detail={"reason": "no_graph", "rc": r.returncode})
            if ev:
                ev(project_id, "graph.failed", repo_name=repo_name, level="warn",
                   message="Code graph build produced no graph", error=(r.stderr or "")[-300:])
            return {"status": "failed", "rc": r.returncode}
        tmp = os.path.join(dest, "graph.json.tmp")
        shutil.move(src, tmp)
        os.replace(tmp, os.path.join(dest, "graph.json"))
        with open(os.path.join(dest, "graph.sha"), "w", encoding="utf-8") as fh:
            fh.write(sha or "")
        if os.path.isdir(os.path.join(outdir, "cache")):
            shutil.rmtree(cache_src, ignore_errors=True)
            shutil.move(os.path.join(outdir, "cache"), cache_src)
        secs = round(time.monotonic() - t0, 1)
        size = os.path.getsize(os.path.join(dest, "graph.json"))
        _bm.hit("graph", "build", tenant_id=tenant_id, ok=True, detail={"secs": secs, "bytes": size})
        if ev:
            ev(project_id, "graph.built", repo_name=repo_name,
               message=f"Code graph built at {(sha or '')[:8]} in {secs}s ({size // 1024} KB)",
               details={"sha": sha, "secs": secs, "bytes": size, "files": n_files})
        return {"status": "built", "sha": sha, "secs": secs, "bytes": size}
    except subprocess.TimeoutExpired:
        _log.warning("graph_store.build_timeout", repo=repo_name, timeout=timeout)
        _bm.hit("graph", "build", tenant_id=tenant_id, ok=False, detail={"reason": "timeout"})
        if ev:
            ev(project_id, "graph.failed", repo_name=repo_name, level="warn",
               message=f"Code graph build timed out after {timeout}s")
        return {"status": "failed", "reason": "timeout"}
    except FileNotFoundError:
        _log.warning("graph_store.cli_missing", repo=repo_name)
        _bm.hit("graph", "build", tenant_id=tenant_id, ok=False, detail={"reason": "cli_missing"})
        return {"status": "failed", "reason": "cli_missing"}
    except Exception as e:  # noqa: BLE001
        _log.warning("graph_store.build_failed", repo=repo_name, error=f"{type(e).__name__}: {str(e)[:160]}")
        _bm.hit("graph", "build", tenant_id=tenant_id, ok=False, detail={"reason": type(e).__name__})
        return {"status": "failed", "reason": type(e).__name__}
    finally:
        shutil.rmtree(outdir, ignore_errors=True)  # never leave artifacts in the working tree
        _release_lock()


def build_for_project(project_id: str, project: dict, *, ev=None) -> list[dict]:
    """After an index pass (worker): build every repo's graph from the clone the
    indexer just used, at the SHA index_meta now holds. Never raises."""
    out: list[dict] = []
    try:
        import db  # noqa: PLC0415
        from workspace.local_repo import get_manager  # noqa: PLC0415
        repos = (project or {}).get("repos") or {}
        tid = (project or {}).get("tenant_id") or ""
        mgr = get_manager(project_id, repos, "", tenant_id=tid)
        with db.get_cursor() as cur:
            cur.execute("SELECT repo_name, last_indexed_sha FROM index_meta WHERE project_id = %s", (project_id,))
            shas = {r["repo_name"]: r["last_indexed_sha"] for r in (cur.fetchall() or [])}
        for alias in repos:
            path: Optional[Path] = None
            try:
                if mgr.is_cloned(alias):
                    path = mgr._get_repo_path(alias)
            except Exception as e:  # noqa: BLE001
                _log.debug("graph_store_clone_lookup_failed", repo=alias, error=type(e).__name__)
            res = build(project_id, alias, path, shas.get(alias) or "", tenant_id=tid, ev=ev)
            res["repo"] = alias
            out.append(res)
    except Exception as e:  # noqa: BLE001
        _log.warning("graph_store.build_for_project_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
    return out


__all__ = ["build", "build_for_project", "enabled", "graph_path", "graphs_for", "info", "repo_dir", "root", "stored_sha"]
