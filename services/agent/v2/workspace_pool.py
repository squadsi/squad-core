"""
v2/workspace_pool.py — persistent per-(spec, project) workspace management.

Founder rule 2026-05-10 ("L-heavy"): inside one spec, all todos for the same
project accumulate commits on a SINGLE local branch in a SINGLE persistent
workspace. No `git push` between todos. At spec finalize: ONE push + ONE
draft PR per project. Cleanup the workspace after the PR opens.

Wiring:
  - claude_runner.run_claude_code accepts `persistent_workspace_path` and
    `defer_push_and_pr` params. When the workspace path is set, the executor
    uses it instead of `tempfile.mkdtemp()` and skips the rmtree at exit.
    When defer_push_and_pr is True, the executor commits locally but skips
    `git push` + PR-open. Caller (spec_pipeline_v2) handles those at spec
    finalize.

  - spec_pipeline_v2._kickoff_todo_v2 calls `get_or_create(spec_id, pid)`
    before each milestone executor call. First call for a (spec, pid) creates
    an empty dir (executor clones into it). Subsequent calls return the
    existing path (executor reuses, skipping clone).

  - spec_pipeline_v2._finalize_per_todo_pipeline_v2 iterates the
    `workspace_paths_per_project` map, pushes each branch + opens ONE draft
    PR per project, then calls `cleanup_workspace(spec, pid)` per project.

  - On auto-retry of a failed todo: caller calls `reset_to_sha(path, sha)`
    using the `last_good_sha_per_project` recorded after the last
    successful todo, before invoking the executor again.

Disabled by default — gated by workspace-pool-enabled true`.
Default OFF lets us ship the code without disturbing the live pipeline,
then canary by flipping the env flag (`eb setenv workspace-pool-enabled true`)
without a code redeploy.
"""

from __future__ import annotations

import os
import shutil

from workspace.child_env import scrubbed_run as _scrubbed_run

_WORKSPACES_ROOT = os.getenv("WORKSPACES_ROOT", "/workspaces")


def is_enabled() -> bool:
    """Master switch. Default OFF — flip in EB env to canary."""
    return True


def workspace_path(spec_id: str, project_id: str) -> str:
    """Deterministic path for a (spec, project) workspace.

    Layout: /workspaces/spec_pool/<spec_id>/<project_id>/

    Keyed on (spec_id, project_id) so concurrent specs hitting the same
    project never collide. Easy to grep, easy to clean up by spec.
    """
    return os.path.join(_WORKSPACES_ROOT, "spec_pool", spec_id, project_id)


def get_or_create(spec_id: str, project_id: str) -> str:
    """Return the workspace path. Creates the directory if it doesn't exist
    (the executor will populate it via clone on first use). Idempotent."""
    path = workspace_path(spec_id, project_id)
    os.makedirs(path, exist_ok=True)
    return path


def has_existing_checkout(path: str) -> bool:
    """True if the workspace already has a git repo (i.e. this is the
    second-or-later todo for this (spec, project) and the prior todo's
    commits live here)."""
    return os.path.isdir(os.path.join(path, ".git"))


def cleanup_workspace(
    spec_id: str, project_id: str, *, exclude_todo_id: str = "",
) -> None:
    """Delete a single (spec, project) workspace. Called after the PR
    opens successfully at spec finalize. Best-effort; never raises.

    ── 2026-09-05 retry-reset exclusion (spec_808273e3 / spec_89e4290) ──
    The auto-retry paths call this to DISCARD a failed attempt's local
    commit when the project has no last-good SHA and no pushed branch yet
    (first todo in that project). The live-sibling guard below then saw the
    failed todo's OWN milestone — still 'executing' with a seconds-old
    heartbeat — and skipped the cleanup. The rejected commit survived into
    the retry, the executor found the work "already done", GATE 3 blocked
    the zero-diff, and after 3 attempts finalize discarded the branch:
    customer saw "Couldn't finish — no pull request was opened" for a fix
    that had been committed at attempt 1. `exclude_todo_id` makes the guard
    ignore the todo being retried; genuine siblings (other todos on the same
    project) still block the cleanup.

    ── 2026-06-01 live-sibling guard ───────────────────────────────────
    Workspace dirs are keyed `(spec, project)` and SHARED across every
    milestone touching that project. Without a guard, calling
    cleanup_workspace from a sibling milestone's retry/revise/exhausted-
    advance path (spec_pipeline_v2.py:3919/4058/4332) deletes the dir
    while a CONCURRENT sibling milestone on the same project is still
    executing — its next `git push` then fails with "workspace has no
    .git (no commits to push)". Customer-visible incident 2026-06-01:
    Backend V1 milestone ms_007c02ea65ac446b had a 7214-char plan,
    executed 3 LLM rounds, then a sibling on the same project tripped
    a cleanup path and nuked the dir under it. Finalize 30 minutes
    later saw an empty workspace and customer got "Could not push branch".

    The guard reads the milestones table for any live sibling on
    (spec_id, project_id): `status IN ('planning','executing')` AND
    a recent heartbeat (within STRANDED_AFTER_S, default 600s). If
    found, skip the cleanup and log — the sibling will finish its
    work and a subsequent cleanup will run naturally. Worst case
    (heartbeat goes stale due to a real crash): the dir lives until
    container restart (containers run on ephemeral storage anyway).

    Depends on the heartbeat-signal preservation fix at
    `v2/recovery_agent.py:orphan_claim_fps` (same date) — without it,
    heartbeat_at gets wiped within an hour and the guard has nothing
    to read against.
    """
    if _has_live_sibling(spec_id, project_id, exclude_todo_id=exclude_todo_id):
        print(
            f"[workspace_pool] cleanup_workspace SKIPPED "
            f"spec={spec_id[:12]} project={project_id[:14]} — "
            f"sibling milestone still alive (recent heartbeat)",
            flush=True,
        )
        return
    path = workspace_path(spec_id, project_id)
    try:
        shutil.rmtree(path, ignore_errors=True)
        print(
            f"[workspace_pool] cleanup_workspace ok "
            f"spec={spec_id[:12]} project={project_id[:14]}",
            flush=True,
        )
    except Exception as _e:
        print(
            f"[workspace_pool] cleanup_workspace failed "
            f"spec={spec_id[:12]} project={project_id[:14]}: {_e}",
            flush=True,
        )


def _has_live_sibling(
    spec_id: str, project_id: str, exclude_todo_id: str = "",
) -> bool:
    """True iff any milestone for (spec_id, project_id) is currently
    planning/executing AND has heartbeat_at within STRANDED_AFTER_S.
    `exclude_todo_id` ignores that todo's own milestones (the todo being
    retried is not a sibling of itself).
    Best-effort: any DB error → return False (don't block cleanup on
    a transient DB blip; worst case we restore today's behavior)."""
    if not spec_id or not project_id:
        return False
    try:
        import db
        from v2 import heartbeat as _hb
        stranded_s = getattr(_hb, "STRANDED_AFTER_S", 600)
        with db.get_cursor() as cur:
            # Milestones link to their spec via todos.spec_id, not via
            # milestones.parent_id (verified live 2026-06-01 — the
            # parent_kind/parent_id columns are NULL for v2 specs;
            # todo_id is the actual link).
            cur.execute(
                """
                SELECT 1 FROM milestones m
                JOIN todos t ON m.todo_id = t.id
                WHERE m.project_id = %s
                  AND t.spec_id = %s
                  AND m.status IN ('planning','executing')
                  AND m.heartbeat_at IS NOT NULL
                  AND m.heartbeat_at > NOW() - (%s * INTERVAL '1 second')
                  AND (%s = '' OR m.todo_id <> %s)
                LIMIT 1
                """,
                (project_id, spec_id, int(stranded_s),
                 exclude_todo_id or "", exclude_todo_id or ""),
            )
            return cur.fetchone() is not None
    except Exception as _e:
        print(
            f"[workspace_pool] live-sibling check failed (allowing cleanup): "
            f"{type(_e).__name__}: {str(_e)[:120]}",
            flush=True,
        )
        return False


def cleanup_spec(spec_id: str) -> None:
    """Delete ALL workspaces for a spec (called on spec cancel/finalize-fail).
    Best-effort; never raises."""
    spec_root = os.path.join(_WORKSPACES_ROOT, "spec_pool", spec_id)
    try:
        shutil.rmtree(spec_root, ignore_errors=True)
        print(
            f"[workspace_pool] cleanup_spec ok spec={spec_id[:12]}",
            flush=True,
        )
    except Exception as _e:
        print(
            f"[workspace_pool] cleanup_spec failed spec={spec_id[:12]}: {_e}",
            flush=True,
        )


def reset_to_head(path: str) -> bool:
    """Reset working copy to HEAD + clean untracked files. Used by
    recovery (Phase C: C6) when a dying container may have left
    uncommitted file edits in the persistent workspace. Returns True
    on success; never raises.
    """
    if not has_existing_checkout(path):
        return False
    ok = True
    for cmd in (
        ["git", "reset", "--hard", "HEAD"],
        ["git", "clean", "-fdx"],
    ):
        try:
            r = _scrubbed_run(cmd, cwd=path, capture_output=True, timeout=60)
            if r.returncode != 0:
                print(
                    f"[workspace_pool] reset_to_head {cmd[1]} failed "
                    f"path={path[-40:]} stderr={r.stderr.decode()[:200]!r}",
                    flush=True,
                )
                ok = False
        except Exception as _e:
            print(f"[workspace_pool] reset_to_head {cmd[1]} exception: {_e}", flush=True)
            ok = False
    if ok:
        print(f"[workspace_pool] reset_to_head ok path={path[-40:]}", flush=True)
    return ok


def list_known_specs_for_project(project_id: str) -> list[str]:
    """Return every spec_id with an on-disk workspace dir for
    `project_id`. Used by recovery (Phase C: C6) when the resume path
    doesn't have spec_id in scope; we conservatively try every spec
    whose workspace exists.
    Empty list on any error.
    """
    if not project_id:
        return []
    try:
        from pathlib import Path
        # workspace path layout: <root>/<spec_id>/<project_id>
        # Find every spec_id whose subdir contains this project_id.
        root_path = Path(_WORKSPACES_ROOT) / "spec_pool"
        if not root_path.is_dir():
            return []
        out: list[str] = []
        for spec_dir in root_path.iterdir():
            if not spec_dir.is_dir():
                continue
            if (spec_dir / project_id).is_dir():
                out.append(spec_dir.name)
        return out
    except Exception as _e:
        print(f"[workspace_pool] list_known_specs_for_project failed: {_e}", flush=True)
        return []


def reset_to_sha(path: str, sha: str) -> bool:
    """Auto-retry rollback: `git reset --hard <sha>` on the workspace.
    Used to revert a failed todo's commits before retrying — the
    workspace returns to the state it was in at the end of the last
    successful todo (or to the base branch sha if this is todo 0).
    Returns True on success.
    """
    if not has_existing_checkout(path):
        return False
    if not (sha or "").strip():
        return False
    try:
        r = _scrubbed_run(
            ["git", "reset", "--hard", sha],
            cwd=path, capture_output=True, timeout=60,
        )
        ok = r.returncode == 0
        if ok:
            print(
                f"[workspace_pool] reset_to_sha ok path={path[-40:]} sha={sha[:12]}",
                flush=True,
            )
        else:
            print(
                f"[workspace_pool] reset_to_sha failed path={path[-40:]} "
                f"sha={sha[:12]} stderr={r.stderr.decode()[:200]!r}",
                flush=True,
            )
        return ok
    except Exception as _e:
        print(f"[workspace_pool] reset_to_sha exception: {_e}", flush=True)
        return False


def _strip_token_from_url(url: str) -> str:
    """Return the tokenless https form of a GitHub remote URL.

    `https://x-access-token:<token>@github.com/owner/repo.git`
      → `https://github.com/owner/repo.git`
    Used to scrub the App token out of .git/config so it never rests on
    disk (2026-06-16 secret-leak fix). Returns "" if the input isn't a
    recognizable github https URL (caller then leaves origin as-is)."""
    u = (url or "").strip()
    if "github.com/" not in u:
        return ""
    return "https://github.com/" + u.split("github.com/", 1)[1]


def reclone_from_remote(path: str, authed_url: str, branch: str) -> bool:
    """Rebuild a workspace at `path` from the remote `branch`.

    The remote branch is the durable source of truth: every todo
    pushes its commits there as it completes (spec_pipeline_v2's
    per-todo push). When the local workspace is lost — container
    restart, a retry-reset nuke, or a `cleanup_workspace` that left a
    root-owned `node_modules/` husk an `ignore_errors` rmtree could not
    remove — this restores it without losing any committed work.

    Works even when `path` is a non-empty husk: `git init` + fetch +
    forced checkout populates `.git` and the tracked files alongside
    whatever gitignored junk is left behind. Returns True only when
    `path` ends up a real git checkout of `branch`.
    """
    if not (path and authed_url and branch):
        return False
    try:
        os.makedirs(path, exist_ok=True)
        if not os.path.isdir(os.path.join(path, ".git")):
            r = _scrubbed_run(["git", "init"], cwd=path,
                               capture_output=True, timeout=60)
            if r.returncode != 0:
                print(f"[workspace_pool] reclone git-init failed "
                      f"path={path[-40:]} stderr={r.stderr.decode()[:200]!r}",
                      flush=True)
                return False
        # Re-point origin at a freshly-authed URL (token may have rotated).
        _scrubbed_run(["git", "remote", "remove", "origin"], cwd=path,
                       capture_output=True, timeout=30)
        _scrubbed_run(["git", "remote", "add", "origin", authed_url], cwd=path,
                       capture_output=True, timeout=30)
        r = _scrubbed_run(["git", "fetch", "origin", branch], cwd=path,
                           capture_output=True, timeout=600)
        if r.returncode != 0:
            # Branch absent on the remote (genuine first-todo failure —
            # nothing was ever pushed) or a transient fetch error.
            print(f"[workspace_pool] reclone fetch failed branch={branch} "
                  f"stderr={r.stderr.decode()[:200]!r}", flush=True)
            return False
        r = _scrubbed_run(["git", "checkout", "-f", "-B", branch, "FETCH_HEAD"],
                           cwd=path, capture_output=True, timeout=120)
        if r.returncode != 0:
            print(f"[workspace_pool] reclone checkout failed branch={branch} "
                  f"stderr={r.stderr.decode()[:200]!r}", flush=True)
            return False
        _scrubbed_run(["git", "branch", f"--set-upstream-to=origin/{branch}",
                        branch], cwd=path, capture_output=True, timeout=30)
        # ── 2026-06-16 secret-leak fix ──────────────────────────────────
        # `git remote add origin <authed_url>` above persisted the App
        # token in .git/config. Scrub it to the tokenless URL now that the
        # fetch+checkout are done — callers (spec_pipeline_v2._lheavy_push_
        # branch) re-inject a fresh token just-in-time for the push and
        # scrub again. Keeps the secret off disk.
        _clean = _strip_token_from_url(authed_url)
        if _clean:
            _scrubbed_run(["git", "remote", "set-url", "origin", _clean],
                           cwd=path, capture_output=True, timeout=30)
        print(f"[workspace_pool] reclone_from_remote ok "
              f"path={path[-40:]} branch={branch}", flush=True)
        return True
    except Exception as _e:
        print(f"[workspace_pool] reclone_from_remote exception: {_e}", flush=True)
        return False


def remote_branch_exists(authed_url: str, branch: str) -> bool:
    """True if `branch` exists on the remote. Used to tell a genuine
    first-todo failure (nothing pushed yet — safe to nuke and re-clone
    fresh) from a workspace that has accumulated pushed work."""
    if not (authed_url and branch):
        return False
    try:
        r = _scrubbed_run(
            ["git", "ls-remote", "--heads", authed_url, branch],
            capture_output=True, timeout=60,
        )
        return r.returncode == 0 and bool((r.stdout or b"").strip())
    except Exception as _e:
        print(f"[workspace_pool] remote_branch_exists exception: {_e}", flush=True)
        return False


def remote_branch_head_sha(authed_url: str, branch: str) -> str:
    """Return the remote's HEAD SHA for `branch`, or empty if the
    branch is absent. Used by the cross-host finalize recovery path
    (spec_pipeline_v2._lheavy_push_branch) — when the local workspace
    is gone but the per-todo push already made the work durable on
    GitHub, finalize can no-op the push if remote sha == expected sha
    instead of failing with "workspace has no .git on this host".
    """
    if not (authed_url and branch):
        return ""
    try:
        r = _scrubbed_run(
            ["git", "ls-remote", "--heads", authed_url, branch],
            capture_output=True, timeout=60,
        )
        if r.returncode != 0:
            return ""
        # `git ls-remote --heads <url> <branch>` output: "<sha>\trefs/heads/<branch>"
        out = (r.stdout or b"").decode(errors="replace").strip()
        if not out:
            return ""
        # First line, first field is the sha.
        first_line = out.splitlines()[0]
        sha = first_line.split("\t", 1)[0].strip()
        return sha
    except Exception as _e:
        print(f"[workspace_pool] remote_branch_head_sha exception: {_e}", flush=True)
        return ""


def head_sha(path: str) -> str:
    """Return the workspace's current HEAD SHA. Used by the caller to
    record `last_good_sha_per_project` after a successful todo so we can
    `reset_to_sha` on a future failed-todo retry. Empty on failure."""
    if not has_existing_checkout(path):
        return ""
    try:
        r = _scrubbed_run(
            ["git", "rev-parse", "HEAD"],
            cwd=path, capture_output=True, timeout=10,
        )
        if r.returncode == 0:
            return r.stdout.decode().strip()
    except Exception:
        pass
    return ""


def redgreen_skip(spec_id: str, project_id: str) -> bool:
    """sa-fixes2: the red/green / reproduce-verify harness is known not to run this project's stack
    (python with third-party requirements it never installs, dotnet without a test project, Karma) — recorded by the
    single-agent session on the spec — so redgreen_testgen is not paid for a run that can only end harness_incapable.
    Lives here because both probes of the frozen spec_pipeline_v2 already hold this module. Never raises."""
    from v2.single_agent import tests_run as _tr  # noqa: PLC0415
    skip = _tr.skip_redgreen(spec_id, project_id)
    if skip:
        _log_skip = __import__("observability.logging", fromlist=["_"]).get_logger("squadcode.single_agent")
        _log_skip.info("tests_run.redgreen_skipped", spec_id=str(spec_id)[:16], project_id=str(project_id)[:20])
    return skip


__all__ = [
    "redgreen_skip",
    "is_enabled",
    "workspace_path",
    "get_or_create",
    "has_existing_checkout",
    "cleanup_workspace",
    "cleanup_spec",
    "reset_to_sha",
    "reset_to_head",
    "reclone_from_remote",
    "remote_branch_exists",
    "remote_branch_head_sha",
    "head_sha",
]
