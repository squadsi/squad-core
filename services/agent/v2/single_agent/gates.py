"""Outer gates on the single agent's working tree (pure + small git helpers).

Each repo is a git checkout whose HEAD is the base; the agent's edits are the
working tree. The same rules Squad enforces on the staged path:
  * no-tests   — test files added/changed when the owner did not ask (v2/no_tests_guard)
  * no-deletion — deleted files, or bodies stubbed out (NotImplemented / empty)
  * route truth — a server route removed/renamed (v2/route_coherence)
  * report-only — any change at all on a "report first / wait for approval" request
"""
from __future__ import annotations

import re
import subprocess

from v2 import test_policy as _tp
from v2.route_coherence import detect_removed_routes

_STUB_ADDED = re.compile(
    r"^\+.*(throw new NotImplementedException|raise NotImplementedError|"
    r"throw new Error\(['\"]not implemented|TODO: implement)", re.I | re.M)


def _git(path: str, *args: str) -> str:
    from workspace.child_env import scrubbed_run  # noqa: PLC0415
    r = scrubbed_run(["git", "-c", "core.quotepath=off", *args], cwd=path,
                     capture_output=True, timeout=120)
    return (r.stdout or b"").decode(errors="replace")


def snapshot(path: str) -> tuple[str, str]:
    """(name-status, unified diff) of the working tree vs HEAD, untracked included."""
    _git(path, "add", "-A", "-N")       # intent-to-add: new files show up in the diff
    return _git(path, "diff", "--name-status", "HEAD"), _git(path, "diff", "HEAD")


def failures(repo: str, name_status: str, diff_text: str, *,
             tests_asked: bool = False, report_only: bool = False) -> list[str]:
    """Plain-language gate failures for one repo (pure)."""
    out: list[str] = []
    rows = [ln.split("\t") for ln in (name_status or "").splitlines() if "\t" in ln]
    if report_only and rows:
        out.append(f"{repo}: this request is report-only (the owner approves implementation "
                   f"later) — revert every file change ({len(rows)} file(s) changed).")
        return out
    deleted = [r[-1] for r in rows if r[0][:1] == "D"]
    if deleted:
        out.append(f"{repo}: files were deleted ({', '.join(deleted[:5])}) — Squad never deletes "
                   "files; restore them and retire the old code by marking it obsolete instead.")
    if not tests_asked:
        tests = [r[-1] for r in rows if r[0][:1] in "ACRMT" and _tp.is_test_path(r[-1])]
        if tests:
            out.append(f"{repo}: test files were added/changed ({', '.join(tests[:5])}) but the "
                       "owner did not ask for tests — revert those test changes.")
    stubs = _STUB_ADDED.findall(diff_text or "")
    if stubs:
        out.append(f"{repo}: {len(stubs)} code body/bodies were replaced by a not-implemented "
                   "stub — keep the existing behaviour and implement it instead.")
    for r in detect_removed_routes(diff_text or "")[:5]:
        out.append(f"{repo}: the server route '{r['route']}' in {r['file']} was removed or renamed "
                   "— keep the existing route working (add the new one alongside if needed).")
    return out


def enforce_hard_rules(path: str, name_status: str, *, tests_asked: bool = False) -> list[str]:
    """After the repair round: deterministically restore deleted files and drop
    unasked test changes, so the PR never carries them. Returns the actions."""
    acts: list[str] = []
    for ln in (name_status or "").splitlines():
        parts = ln.split("\t")
        if len(parts) < 2:
            continue
        st, p = parts[0][:1], parts[-1]
        if st == "D":
            _git(path, "checkout", "HEAD", "--", p)
            acts.append(f"restored {p}")
        elif not tests_asked and _tp.is_test_path(p) and st in "ACRMT":
            if st == "M" or st == "T":
                _git(path, "checkout", "HEAD", "--", p)
            else:
                _git(path, "rm", "-q", "-f", "--cached", "--ignore-unmatch", "--", p)
                _git(path, "clean", "-q", "-f", "--", p)
            acts.append(f"dropped test change {p}")
    return acts


def revert_all(path: str) -> None:
    """Report-only run: throw away anything the agent touched."""
    try:
        _git(path, "reset", "-q", "--hard", "HEAD")
        _git(path, "clean", "-q", "-fd")
    except (OSError, subprocess.SubprocessError) as e:
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("squadcode.single_agent").warning("single_agent.revert_failed", error=str(e)[:200])
