"""v2/self_heal_commit.py — the fix Squad's build self-heal made is COMMITTED, so the branch that is pushed is the code
that was built.

sq-banner-pr (owner 2026-11-24, acmeapp#150): Squad's quiet build of the PR head failed on
«TS2339: Property 'bannerConfig' does not exist on type 'PublicFunnelResolveResult'» (public-funnel-runner.component.ts,
left on the base branch by acmeapp#149); the build self-heal edited that line
(\x60res.bannerConfig\x60 → \x60res.funnel?.bannerConfig\x60) and the rebuild passed — but the edit stayed UNCOMMITTED in the
workspace: the preflight agent is told «do NOT run git commit/push — the framework handles that», and neither
finalize (_lheavy_push_branch) nor build_proof.prove_pr («self-heal commits are pushed», local HEAD == PR head →
nothing to push) ever committed it. So a build verdict could say «it builds» about a tree the PR does not contain.

commit(ws) (, env > feature_flags row > on; "off" = the previous behaviour): after a GREEN
preflight, every tracked file the self-heal changed plus new source files it created (never build output, dependency
folders or large files) are committed as one «fix(squad): make the change build …» commit on the workspace
branch; finalize's push / prove_pr's push then ship it on the same PR. Returns the new sha ('' = nothing to commit).
Never raises.
"""
from __future__ import annotations

import os
import subprocess

from observability.logging import get_logger

_log = get_logger("squadcode.self_heal_commit")

_OFF = ("0", "off", "false", "no")
_ARTIFACT_DIRS = ("node_modules/", "dist/", "build/", "bin/", "obj/", "target/", ".angular/", "coverage/", ".next/",
                  ".nuxt/", "out/", "__pycache__/", ".gradle/", ".dart_tool/", "vendor/", ".sqj/", "graphify-out/")
_MAX_NEW_BYTES = 512 * 1024


def on(tenant_id: str = "") -> bool:
    return True


def _git(ws: str, *args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=ws, capture_output=True, text=True, timeout=timeout, check=False)


def new_sources(ws: str, untracked: list) -> list:
    """PURE-ish. The untracked files worth committing: not under build / dependency folders, not large."""
    out = []
    for p in untracked:
        p = str(p or "").strip()
        if not p or any(("/" + p).find("/" + d) >= 0 for d in _ARTIFACT_DIRS):
            continue
        try:
            if os.path.getsize(os.path.join(ws, p)) > _MAX_NEW_BYTES:
                continue
        except OSError as e:
            _log.debug("self_heal_commit.stat_failed", error=type(e).__name__)
            continue
        out.append(p)
    return out


STATIC_MARK = "squad-static-repair"   # .git/<this>: files the static-check repair changed (agent/ci/static_repair.py)


def mark_static(ws: str, files: list) -> None:
    """Record the files the static-check repair changed, so their commit is titled as a static-check fix. Never raises."""
    try:
        path = os.path.join(ws, ".git", STATIC_MARK)
        if not files or not os.path.isdir(os.path.dirname(path)):
            return
        old = set()
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                old = {ln.strip() for ln in fh if ln.strip()}
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(sorted(old | {str(f).strip() for f in files if str(f).strip()})) + "\n")
    except OSError as e:
        _log.debug("self_heal_commit.mark_failed", error=type(e).__name__)


def dirty(ws: str) -> set:
    """The files commit(ws) would commit now (tracked edits + new source files). Never raises."""
    try:
        changed = {ln[3:].split(" -> ")[-1] for ln in (_git(ws, "status", "--porcelain").stdout or "").splitlines()
                   if len(ln) > 3 and ln[:2].strip() and not ln.startswith("??")}
        new = new_sources(ws, (_git(ws, "ls-files", "--others", "--exclude-standard").stdout or "").splitlines())
        return changed | set(new)
    except Exception as e:  # noqa: BLE001
        _log.debug("self_heal_commit.dirty_failed", error=type(e).__name__)
        return set()


def _static_files(ws: str) -> set:
    try:
        with open(os.path.join(ws, ".git", STATIC_MARK), encoding="utf-8") as fh:
            return {ln.strip() for ln in fh if ln.strip()}
    except OSError as e:          # no marker: the static-check repair changed nothing here
        _log.debug("self_heal_commit.no_static_mark", error=type(e).__name__)
        return set()


def subject_for(files: list, static_files: set, whitespace_only: bool) -> tuple:
    """PURE. (subject text, commit type) of the self-heal commit. Only static-repair files → a static-check fix
    («style» when the edit is whitespace-only); anything else is the build self-heal (pytest #14853 run 4)."""
    head = (files[0] if len(files) == 1 else f"{len(files)} files")
    if files and static_files and set(files) <= static_files:
        if whitespace_only:
            return f"format to satisfy the repository's static checks ({head})", "style"
        return f"resolve new static-check errors ({head})", "fix"
    return f"make the change build — Squad's build self-heal ({head})", "fix"


def commit(ws: str, tenant_id: str = "") -> str:
    """Commit the self-heal's edits in workspace ws. '' when there is nothing to commit / flag off. Never raises."""
    try:
        if not ws or not os.path.isdir(os.path.join(ws, ".git")) or not on(tenant_id):
            return ""
        changed = [ln[3:] for ln in (_git(ws, "status", "--porcelain").stdout or "").splitlines()
                   if len(ln) > 3 and ln[:2].strip() and not ln.startswith("??")]
        untracked = new_sources(ws, (_git(ws, "ls-files", "--others", "--exclude-standard").stdout or "").splitlines())
        if not changed and not untracked:
            return ""
        _git(ws, "add", "-u")
        if untracked:
            _git(ws, "add", "--", *untracked)
        files = sorted({*(c.split(" -> ")[-1] for c in changed), *untracked})
        ws_only = _git(ws, "diff", "--cached", "--quiet", "-w", "--ignore-blank-lines").returncode == 0 and not untracked
        static_files = _static_files(ws)
        text, kind = subject_for(files, static_files, ws_only)
        _log.info("self_heal_commit.subject", kind=kind, files=len(files), static_files=len(static_files),
                  static=bool(files) and set(files) <= static_files)
        c = _git(ws, *__import__("branding").git_identity(),
                 "commit", "-m", __import__("branding").commit_subject(text, kind))
        if c.returncode != 0:
            _log.warning("self_heal_commit.commit_failed", error=(c.stderr or c.stdout or "")[:200])
            return ""
        try:
            os.remove(os.path.join(ws, ".git", STATIC_MARK))
        except OSError as e:
            _log.debug("self_heal_commit.mark_not_removed", error=type(e).__name__)
        sha = (_git(ws, "rev-parse", "HEAD").stdout or "").strip()
        _log.info("self_heal_commit.committed", sha=sha[:12], files=len(files))
        return sha
    except Exception as e:  # noqa: BLE001
        _log.warning("self_heal_commit.failed", error=type(e).__name__)
        return ""


__all__ = ["on", "commit", "new_sources", "mark_static", "subject_for", "dirty", "STATIC_MARK"]
