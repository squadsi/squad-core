"""workspace/read_ref.py — serve READ-ONLY repo operations from an open PR's
branch (origin/<branch>) instead of the shared clone's working tree.

2026-11-08 F2: a same-PR thread
follow-up must READ the open PR's branch, not the base clone (forensic
v1API#416 / S-DGHRAZ: discovery + both planner tiers read main, where the failing
line didn't exist → BLOCKED). Inside `read_ref_scope({project_id: branch})`
the read methods of that project's LocalRepoManager (read_file / list_dir /
search_files / file_exists) are answered through git (show / ls-tree / grep)
at origin/<branch> — the shared working tree is never switched. Writes,
commits and the executor are never inside a scope. Ref not fetchable → None →
the manager reads its working tree exactly as before. No scope (every
non-follow-up run) → `serve` returns None after one ContextVar read.
"""
from __future__ import annotations

import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.read_ref")

_READ_REFS: ContextVar[Optional[dict]] = ContextVar("sq_read_refs", default=None)
_REF_FETCHED: dict = {}
_REF_TTL_S = 120
_SAFE_BRANCH = re.compile(r"^[\w][\w./-]{0,200}$")


@contextmanager
def read_ref_scope(refs: Optional[dict]):
    """Serve reads of project P from origin/refs[P] for the duration (no-op for {})."""
    tok = _READ_REFS.set(dict(refs) if refs else None)
    try:
        yield
    finally:
        _READ_REFS.reset(tok)


def current_read_refs() -> dict:
    return dict(_READ_REFS.get() or {})


def bind_read_refs(fn):
    """`fn` carrying the active read scope into a worker thread
    (`loop.run_in_executor` does not copy contextvars). No scope → `fn` itself."""
    refs = _READ_REFS.get()
    if not refs:
        return fn

    def _bound(*a, **k):
        tok = _READ_REFS.set(refs)
        try:
            return fn(*a, **k)
        finally:
            _READ_REFS.reset(tok)
    return _bound


def _ref_for(mgr: Any, alias: str) -> str:
    """'origin/<branch>' when a read scope pins this manager's project, else ''."""
    refs = _READ_REFS.get()
    if not refs:
        return ""
    br = str(refs.get(getattr(mgr, "project_id", "")) or "").strip()
    if not br:
        return ""
    if not _SAFE_BRANCH.match(br) or ".." in br:
        _log.warning("read_ref_unsafe_branch", alias=alias)
        return ""
    try:
        repo_path = mgr.ensure_repo(alias)
        key = (str(repo_path), br)
        hit = _REF_FETCHED.get(key)
        now = time.time()
        if hit is None or now - hit[0] > _REF_TTL_S:
            mgr._run_git_authed(alias, repo_path, "fetch", "--depth", "1", "origin",
                                f"+refs/heads/{br}:refs/remotes/origin/{br}", check=False)
            ok = mgr._run_git(repo_path, "rev-parse", "--verify", "--quiet",
                              f"refs/remotes/origin/{br}", check=False).returncode == 0
            _REF_FETCHED[key] = (now, ok)
            _log.info("read_ref_fetched", project=str(mgr.project_id)[:20], alias=alias, branch=br,
                      available=ok)
        else:
            ok = hit[1]
        return f"origin/{br}" if ok else ""
    except Exception as e:  # noqa: BLE001 — never break a read; the clone serves it
        _log.warning("read_ref_unavailable", alias=alias, error=f"{type(e).__name__}: {str(e)[:120]}")
        return ""


def _rel(file_path: str) -> str:
    rel = str(file_path or "").replace("\\", "/").strip()
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise PermissionError(f"Path traversal blocked: {file_path}")
    return "/".join(parts)


def _type(mgr: Any, repo_path: Path, ref: str, rel: str) -> str:
    r = mgr._run_git(repo_path, "cat-file", "-t", f"{ref}:{rel}", check=False)
    return (r.stdout or "").strip() if r.returncode == 0 else ""


def _read_file(mgr: Any, alias: str, ref: str, file_path: str) -> str:
    repo_path = mgr._get_repo_path(alias)
    rel = _rel(file_path)
    kind = _type(mgr, repo_path, ref, rel) if rel else "tree"
    if kind == "tree":
        raise IsADirectoryError(f"Path is a directory: {file_path}")
    if kind != "blob":
        raise FileNotFoundError(f"File not found: {file_path}")
    r = mgr._run_git(repo_path, "show", f"{ref}:{rel}", check=False)
    if r.returncode != 0:
        raise FileNotFoundError(f"File not found: {file_path}")
    return r.stdout or ""


def _list_dir(mgr: Any, alias: str, ref: str, dir_path: str = "") -> list:
    repo_path = mgr._get_repo_path(alias)
    rel = _rel(dir_path)
    if rel and _type(mgr, repo_path, ref, rel) != "tree":
        raise FileNotFoundError(f"Directory not found: {dir_path}")
    r = mgr._run_git(repo_path, "ls-tree", "-l", f"{ref}:{rel}" if rel else ref, check=False)
    if r.returncode != 0:
        raise FileNotFoundError(f"Directory not found: {dir_path}")
    items = []
    for line in (r.stdout or "").splitlines():
        meta, _, name = line.partition("\t")
        bits = meta.split()
        if len(bits) < 4 or not name or name == ".git":
            continue
        is_dir = bits[1] == "tree"
        size = int(bits[3]) if (not is_dir and bits[3].isdigit()) else 0
        items.append({"name": name, "type": "dir" if is_dir else "file", "size": size})
    return sorted(items, key=lambda i: i["name"])


def _file_exists(mgr: Any, alias: str, ref: str, file_path: str) -> bool:
    try:
        rel = _rel(file_path)
    except PermissionError as e:
        _log.warning("read_ref_traversal_blocked", error=str(e)[:120])
        return False
    return bool(rel) and bool(_type(mgr, mgr._get_repo_path(alias), ref, rel))


def _pathspecs(file_glob: str) -> list:
    """The working-tree search's 'grep --include GLOB' as git pathspecs (2026-11-08,
    read_ref_search_rc rc=128 ×4 on #416): a bare name / '*.cs' matches the BASENAME in any
    directory (':(glob)**/APIService.cs' — a plain 'APIService.cs' pathspec only matched the
    repo root), '{a,b}' is expanded, a leading './' or '/' is dropped (an absolute or '../'
    pathspec is fatal: 'outside repository')."""
    g = str(file_glob or "").strip()
    if not g or g in ("*", "**", "**/*"):
        return []
    m = re.search(r"\{([^{}]*)\}", g)
    alts = [g[:m.start()] + a + g[m.end():] for a in m.group(1).split(",")] if m else [g]
    out = []
    for a in alts:
        a = a.strip().replace("\\", "/")
        while a.startswith(("./", "/")):
            a = a[2:] if a.startswith("./") else a[1:]
        if not a or ".." in a.split("/"):
            continue
        spec = f":(glob){a}" if "/" in a else f":(glob)**/{a}"
        if spec not in out:
            out.append(spec)
    return out


_REGEX_ERR = re.compile(r"regular expression|Invalid|Unmatched|Trailing backslash|repetition", re.I)


def _search(mgr: Any, alias: str, ref: str, pattern: str, file_glob: str = "*") -> list:
    repo_path = mgr._get_repo_path(alias)
    specs = _pathspecs(file_glob)
    if file_glob and file_glob not in ("*", "**", "**/*") and not specs:
        _log.warning("read_ref_search_rc", rc=128, reason="pathspec_rejected")
        return []
    tail = (["--", *specs] if specs else [])

    def _run(mode: str):
        return mgr._run_git(repo_path, "grep", "-n", "-I", mode, "-e", pattern, ref, *tail,
                            check=False, deadline=300)
    try:
        r = _run("-E")
        if r.returncode not in (0, 1):
            # git's POSIX ERE is stricter than GNU grep -E (the working-tree search): a
            # '(?i)…', a leading '*', an unmatched '{' / '[' is fatal here (rc 128) but a
            # literal or a perl regex there. Retry as perl (-P, when built in), then literal.
            first = r.returncode
            why = "regex" if _REGEX_ERR.search(r.stderr or "") else "other"
            for mode in (("-P", "-F") if why == "regex" else ()):
                r2 = _run(mode)
                if r2.returncode in (0, 1):
                    _log.info("read_ref_search_retried", rc=first, mode=mode)
                    r = r2
                    break
            if r.returncode not in (0, 1):
                _log.warning("read_ref_search_rc", rc=r.returncode, reason=why)
                return []
    except Exception as e:  # noqa: BLE001 — same contract as search_files: [] on failure
        _log.warning("read_ref_search_failed", error=f"{type(e).__name__}: {str(e)[:120]}")
        return []
    matches, pre = [], ref + ":"
    for line in (r.stdout or "").splitlines():
        if line.startswith(pre):
            line = line[len(pre):]
        parts = line.split(":", 2)
        if len(parts) >= 3 and parts[1].isdigit():
            matches.append({"file": parts[0], "line": int(parts[1]), "content": parts[2][:200]})
        if len(matches) >= 50:
            break
    return matches


_OPS = {"read_file": _read_file, "list_dir": _list_dir, "file_exists": _file_exists,
        "search_files": _search}


def serve(mgr: Any, op: str, alias: str, *args: Any) -> Any:
    """LocalRepoManager hook: the op's result read at the pinned PR branch, or
    None (no scope / project not pinned / ref unavailable → the caller reads its
    working tree as before). FileNotFoundError / IsADirectoryError /
    PermissionError propagate exactly like the working-tree methods."""
    if not _READ_REFS.get():
        return None
    ref = _ref_for(mgr, alias)
    if not ref:
        return None
    return _OPS[op](mgr, alias, ref, *args)


__all__ = ["read_ref_scope", "current_read_refs", "bind_read_refs", "serve"]
