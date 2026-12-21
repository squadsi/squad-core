"""integrations/sibling_source.py — the sandbox build of a repo whose build files reach a SIBLING repo of the same
workspace (sq-sibbuild, 2026-11-24).

Acme sso: SSO.csproj has <ProjectReference Include="../AcmeAPI/ACA.Data/ACA.Data.csproj"/> (backslashes). The CodeBuild
preflight zipped sso ALONE, so every sandbox build since 11-22 was red (CS0246 'ACA_DEF_User' / 'IClaimsHelper' /
'DataContext', CS0234 'ACA.Services') and Squad's PRs (sso#57, 58, 59, 60, 64) stayed drafts — a build Squad could
never pass, not a code error. Only the journey's full stack laid the siblings out (v2/journey/layout.py).

build-sandbox-siblings (default on; env > feature_flags row > on; rollback = the row 'off'):
  1. refs:     the repo's build files are read with v2/journey/layout.refs(); only BUILD references that LEAVE the
               repo count (no outside reference → nothing changes, the zip is the repo alone as before).
  2. fetch:    the other repos of the same workspace (else tenant) are cloned shallow at their base branch
               (workspace.branch_resolver + initiatives.goal_run._clone + the GitHub App token) into a staging dir
               OUTSIDE the customer workspace — repos named in a reference first, the rest only while a reference
               is still unresolved. Nothing here knows a repo name.
  3. layout:   layout.plan() matches each reference to the repo whose real files end with the referenced path and
               solves the folder positions; ONLY the PR repo's connected group is kept (small zip — the spirit of
               the journey's zip_scope) and the siblings lose their .git (sibling code can never be pushed).
  4. build:    the PR repo is copied (no .git / build output) into its planned folder; THAT tree is the CodeBuild
               source and every buildspec phase cds into the repo's own folder first. The customer workspace and
               its git branch are never touched; the clones are cached per (spec, repo) for TTL_S and only the repo
               copy is refreshed for each self-heal round.
  5. guard:    self-heal may only edit the PR repo: edits outside it, or under a top folder that mirrors a sibling
               (absent at staging time), are reverted / dropped (guard_edits); the build log names a sibling's
               files ../<sibling>/… with a read-only note (relabel).
Never raises: any failure → None → the build runs exactly as before (repo alone).
"""
from __future__ import annotations

import os
import posixpath
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

from observability.logging import get_logger

log = get_logger("squadcode.sibling_source")

_OFF = ("0", "off", "false", "no")
TTL_S = 3 * 3600
MAX_SIBLINGS = 12
_COPY_SKIP = frozenset({".git", "node_modules", "bin", "obj", ".vs", ".idea", "__pycache__", ".venv", "venv",
                        ".angular", ".next", ".nuxt", ".cache", "dist", "coverage", "target", ".gradle"})
_CB_PATH = re.compile(r"(/codebuild/output/[^/\s]+/src/)([^\s\[\]\"'():,;]*)")
NOTE = ("[sibling repos] {names} {be} laid next to this repository ONLY so the build can compile its project "
        "references; READ-ONLY — never edit files under ../ — fix only files of this repository.")

_CACHE: dict = {}
_LOCK = threading.Lock()
_KEY_LOCKS: dict = {}


@dataclass
class Staged:
    """root = the zip root; rel = the PR repo's folder inside it; siblings = {repo: folder inside root}."""
    root: str
    rel: str
    siblings: dict
    base: str
    repo: str
    cwd: str
    top: frozenset = field(default_factory=frozenset)    # the repo's own top-level entries at staging time
    at: float = 0.0


def enabled(tenant_id: str = "") -> bool:
    """env > feature_flags row (tenant > global) > on."""
    return True


def outside_refs(cwd: str) -> list:
    """The repo's BUILD references that leave the repo (layout.refs(): BUILD_KINDS + solution project lists)."""
    from v2.journey import layout  # noqa: PLC0415
    kinds = layout.BUILD_KINDS | {"sln_project"}
    return [r for r in layout.refs(cwd) if r["kind"] in kinds and layout._outside(r["target"])]


def workspace_repos(project_id: str, tenant_id: str = "") -> tuple:
    """(this project's 'Owner/name', [(sibling 'Owner/name', base branch, project_id)]) of the same workspace
    (else tenant). Reads the projects table only."""
    from initiatives import store  # noqa: PLC0415
    db = store._db()
    me = db.fetch_one("SELECT id, repos, workspace_id, tenant_id FROM projects WHERE id = %s", (project_id,)) or {}
    mine = store._github_names(me.get("repos"))
    if me.get("workspace_id"):
        rows = db.fetch_all("SELECT id, repos, default_branch FROM projects WHERE workspace_id = %s ORDER BY name",
                            (me["workspace_id"],))
    else:
        rows = db.fetch_all("SELECT id, repos, default_branch FROM projects WHERE tenant_id = %s ORDER BY name",
                            (me.get("tenant_id") or tenant_id,))
    out, seen = [], {g.lower() for g in mine}
    for r in rows or []:
        for gh in store._github_names(r.get("repos")):
            if gh.lower() not in seen:
                seen.add(gh.lower())
                out.append((gh, r.get("default_branch"), str(r.get("id") or "")))
    return (mine[0] if mine else ""), out[:MAX_SIBLINGS]


def _clone_sibling(gh: str, branch: Optional[str], dest: str, project_id: str) -> None:
    """Shallow, at the sibling's base branch, with the GitHub App token (the existing journey clone helpers)."""
    from initiatives.goal_run import _clone  # noqa: PLC0415
    from v2.epics.merge_watch import _token_for  # noqa: PLC0415
    from workspace.branch_resolver import resolve_clone_branch  # noqa: PLC0415
    tok = _token_for(gh) or ""
    br = resolve_clone_branch(gh, branch, token=tok or None, project_id=project_id, site="sandbox_siblings")
    _clone(gh, br, dest, tok)


def _hinted(sibs: list, outs: list) -> tuple:
    """(repos whose name is a folder of some outside reference, the rest) — a fetch ORDER, never a decision."""
    words = {seg.lower() for r in outs for seg in r["target"].split("/") if seg not in ("..", ".", "")}
    first = [s for s in sibs if s[0].split("/")[-1].lower() in words]
    return first, [s for s in sibs if s not in first]


def _component(p: dict, me: str) -> list:
    """The repos the PR repo's build reaches (transitively) through matched references."""
    edges: dict = {}
    for m in p.get("matched") or []:
        if m.get("to") and m["to"] != m["repo"]:
            edges.setdefault(m["repo"], set()).add(m["to"])
    seen, stack = {me}, [me]
    while stack:
        for y in sorted(edges.get(stack.pop(), ())):
            if y not in seen:
                seen.add(y)
                stack.append(y)
    return sorted(seen - {me})


def _unresolved(p: dict, me: str) -> int:
    return len([m for m in (p.get("missing") or []) + (p.get("ambiguous") or []) if m.get("repo") == me])


def _safe_rel(d: str) -> bool:
    d = posixpath.normpath(d or ".")
    return d not in (".", "..") and not d.startswith(("../", "/"))


def _nested(a: str, b: str) -> bool:
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def _copy_repo(cwd: str, dest: str) -> None:
    def ignore(d, names):
        return [n for n in names if n in _COPY_SKIP and os.path.isdir(os.path.join(d, n))]
    if os.path.isdir(dest):
        shutil.rmtree(dest)
    shutil.copytree(cwd, dest, symlinks=True, ignore=ignore)


def _stage_root() -> str:
    root = "/workspaces/sibling_stage" if os.path.isdir("/workspaces") else os.path.join(tempfile.gettempdir(), "sqsib")
    os.makedirs(root, exist_ok=True)
    return root


def _purge(root: str, now: float) -> None:
    """Drop stagings older than TTL_S (memory + disk, also leftovers of a previous process)."""
    with _LOCK:
        for k in [k for k, s in _CACHE.items() if now - s.at > TTL_S or not os.path.isdir(s.base)]:
            shutil.rmtree(_CACHE.pop(k).base, ignore_errors=True)
        live = {s.base for s in _CACHE.values()}
    try:
        for n in os.listdir(root):
            p = os.path.join(root, n)
            if n.startswith("sqsib-") and p not in live and now - os.path.getmtime(p) > TTL_S:
                shutil.rmtree(p, ignore_errors=True)
    except OSError as e:
        log.debug("sibling_source.purge_failed", error=type(e).__name__)


def _key_lock(key: tuple) -> threading.Lock:
    with _LOCK:
        return _KEY_LOCKS.setdefault(key, threading.Lock())


def stage(cwd: str, *, spec_id: str = "", project_id: str = "", tenant_id: str = "",
          repos_fn: Optional[Callable] = None, clone_fn: Optional[Callable] = None,
          root: Optional[str] = None) -> Optional[Staged]:
    """The build source for cwd laid out with its sibling repos, or None (= build cwd alone, as before).
    Never raises."""
    try:
        if not cwd or not os.path.isdir(cwd) or not enabled(tenant_id):
            return None
        outs = outside_refs(cwd)
        if not outs:
            return None
        cwd = os.path.realpath(cwd)
        root = root or _stage_root()
        now = time.time()
        _purge(root, now)
        key = (spec_id or "", cwd)
        with _key_lock(key):
            st = _CACHE.get(key)
            if st is not None and os.path.isdir(st.root):
                _copy_repo(cwd, os.path.join(st.root, st.rel))      # the self-heal's latest edits
                st.at = now
                return st
            st = _fresh(cwd, outs, project_id=project_id, tenant_id=tenant_id, root=root,
                        repos_fn=repos_fn or workspace_repos, clone_fn=clone_fn or _clone_sibling)
            if st is not None:
                st.at = now
                with _LOCK:
                    _CACHE[key] = st
            return st
    except Exception as e:  # noqa: BLE001 — never break the build: it runs as before
        log.warning("sibling_source.stage_failed", project_id=(project_id or "")[:16],
                    error=f"{type(e).__name__}: {str(e)[:200]}")
        return None


def _fetch(sibs: list, outs: list, me: str, roots: dict, clones: str, clone_fn: Callable) -> Optional[dict]:
    """Clone hinted siblings first; the rest only while a reference of the PR repo is still unresolved."""
    from v2.journey import layout  # noqa: PLC0415
    p = None
    for batch in _hinted(sibs, outs):
        for gh, br, pid in batch:
            short = gh.split("/")[-1]
            if short in roots:
                continue
            try:
                clone_fn(gh, br, os.path.join(clones, short), pid)
                roots[short] = os.path.join(clones, short)
            except Exception as e:  # noqa: BLE001 — a sibling that cannot be cloned is reported, not fatal
                log.warning("sibling_source.clone_failed", repo=gh[:120], error=f"{type(e).__name__}: {str(e)[:160]}")
        if len(roots) > 1:
            p = layout.plan(roots)
            if _component(p, me) and not _unresolved(p, me):
                break
    return p


def _fresh(cwd: str, outs: list, *, project_id: str, tenant_id: str, root: str, repos_fn: Callable,
           clone_fn: Callable) -> Optional[Staged]:
    self_gh, sibs = repos_fn(project_id, tenant_id)
    me = (self_gh.split("/")[-1] if self_gh else "") or os.path.basename(cwd)
    if not sibs:
        log.info("sibling_source.no_workspace_repos", project_id=project_id[:16], refs=len(outs))
        return None
    base = tempfile.mkdtemp(prefix="sqsib-", dir=root)
    clones = os.path.join(base, "clones")
    roots = {me: cwd}
    try:
        p = _fetch(sibs, outs, me, roots, clones, clone_fn)
        comp = _component(p, me) if p else []
        if not comp:
            log.info("sibling_source.no_match", project_id=project_id[:16], refs=len(outs),
                     missing=[m.get("path") for m in ((p or {}).get("missing") or [])][:4])
            shutil.rmtree(base, ignore_errors=True)
            return None
        dirs = {n: posixpath.normpath(p["dirs"][n]) for n in [me, *comp]}
        if not all(_safe_rel(d) for d in dirs.values()) or any(_nested(dirs[me], dirs[n]) for n in comp):
            log.warning("sibling_source.layout_unusable", project_id=project_id[:16], dirs=str(dirs)[:300])
            shutil.rmtree(base, ignore_errors=True)
            return None
        tree = os.path.join(base, "tree")
        for n in comp:
            dst = os.path.join(tree, dirs[n])
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            os.rename(roots[n], dst)
            shutil.rmtree(os.path.join(dst, ".git"), ignore_errors=True)      # read-only: nothing to push from
        shutil.rmtree(clones, ignore_errors=True)
        _copy_repo(cwd, os.path.join(tree, dirs[me]))
        log.info("sibling_source.staged", project_id=project_id[:16], repo=me, rel=dirs[me],
                 siblings=",".join(f"{n}->{dirs[n]}" for n in comp)[:300], unresolved=_unresolved(p, me))
        return Staged(root=tree, rel=dirs[me], siblings={n: dirs[n] for n in comp}, base=base, repo=me, cwd=cwd,
                      top=frozenset(os.listdir(cwd)))
    except Exception:
        shutil.rmtree(base, ignore_errors=True)
        raise


def rebase_buildspec(spec_yaml: str, rel: str) -> Optional[str]:
    """The buildspec run from the zip root: every phase first cds into the repo's own folder; relative cache /
    artifact paths follow it. None = unparseable (the caller builds the repo alone, as before)."""
    try:
        import yaml  # noqa: PLC0415
        d = yaml.safe_load(spec_yaml or "")
    except Exception as e:  # noqa: BLE001
        log.warning("sibling_source.buildspec_unparseable", error=type(e).__name__)
        return None
    if not isinstance(d, dict) or not isinstance(d.get("phases"), dict):
        return None
    cd = 'cd "$CODEBUILD_SRC_DIR"/' + shlex.quote(rel)
    for ph in d["phases"].values():
        if isinstance(ph, dict) and isinstance(ph.get("commands"), list):
            ph["commands"] = [cd, *ph["commands"]]
    for sec, k in (("cache", "paths"), ("artifacts", "files")):
        v = d.get(sec) if isinstance(d.get(sec), dict) else {}
        if isinstance(v.get(k), list):
            v[k] = [x if not isinstance(x, str) or x.startswith(("/", "~")) else posixpath.join(rel, x) for x in v[k]]
    if isinstance(d.get("artifacts"), dict) and isinstance(d["artifacts"].get("base-directory"), str):
        d["artifacts"]["base-directory"] = posixpath.join(rel, d["artifacts"]["base-directory"])
    return yaml.safe_dump(d, sort_keys=False, default_flow_style=False, width=10_000)


def relabel(output: str, st: Staged) -> str:
    """Build log paths as the repo-alone build printed them: the repo's own files without its folder, a sibling's
    files as ../<sibling>/… plus ONE read-only note (the self-heal must not try to fix them)."""
    if not output:
        return output
    me = st.rel.rstrip("/") + "/"
    sibs = sorted(st.siblings.values(), key=len, reverse=True)

    def sub(m: re.Match) -> str:
        pre, path = m.group(1), m.group(2)
        if path.startswith(me):
            return pre + path[len(me):]
        for d in sibs:
            dd = d.rstrip("/") + "/"
            if path.startswith(dd):
                return posixpath.relpath(d, st.rel) + "/" + path[len(dd):]
        return m.group(0)

    names = ", ".join(sorted(posixpath.relpath(d, st.rel) for d in st.siblings.values()))
    return _CB_PATH.sub(sub, output) + "\n" + NOTE.format(names=names, be="is" if len(st.siblings) == 1 else "are")


def guard_edits(cwd: str, fixed: list) -> list:
    """Self-heal edits allowed for the PR repo only. With a sibling staging for cwd: an edit outside the repo is
    dropped; an edit inside the repo under a top folder named like a sibling that the repo did not have at staging
    time is reverted (git checkout / removed). → the kept edits. No staging → unchanged. Never raises."""
    try:
        real = os.path.realpath(cwd or ".")
        with _LOCK:
            st = next((s for s in _CACHE.values() if s.cwd == real), None)
        if st is None or not fixed:
            return fixed
        mirror = {posixpath.basename(d.rstrip("/")).lower() for d in st.siblings.values()} | \
            {n.lower() for n in st.siblings}
        kept, rejected = [], []
        for f in fixed:
            full = os.path.realpath(f if os.path.isabs(f) else os.path.join(real, f))
            rel = os.path.relpath(full, real).replace(os.sep, "/")
            if rel == ".." or rel.startswith("../"):
                rejected.append(f)
                continue
            top = rel.split("/")[0]
            if top.lower() in mirror and top not in st.top:
                _revert(real, rel)
                rejected.append(f)
                continue
            kept.append(f)
        if rejected:
            log.warning("sibling_source.sibling_edit_rejected", repo=st.repo, files=",".join(rejected)[:300])
        return kept
    except Exception as e:  # noqa: BLE001
        log.warning("sibling_source.guard_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
        return fixed


def _revert(cwd: str, rel: str) -> None:
    r = subprocess.run(["git", "-C", cwd, "ls-files", "--error-unmatch", "--", rel], capture_output=True, timeout=30)
    if r.returncode == 0:
        subprocess.run(["git", "-C", cwd, "checkout", "--", rel], capture_output=True, timeout=30)
        return
    p = os.path.join(cwd, rel)
    if os.path.isfile(p) or os.path.islink(p):
        os.unlink(p)


__all__ = ["Staged", "enabled", "guard_edits", "outside_refs", "rebase_buildspec", "relabel", "stage",
           "workspace_repos"]
