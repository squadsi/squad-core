"""test_workspace_pool — the remote branch is the durable source of truth.

Regression cover for the spec_1510c00f95b348c2 data-loss bug: a
retry-reset misread an empty `last_good_sha` as a first-todo failure
and `cleanup_workspace`-nuked a workspace holding two completed todos'
committed-but-unpushed work. The permanent fix pushes every todo to
the remote branch and rebuilds a lost workspace from it.

`reclone_from_remote` must recover a workspace from the remote branch
even when the local dir is a root-owned `node_modules` husk that an
`ignore_errors` rmtree could not fully remove.
"""
from __future__ import annotations

import os
import subprocess

from v2 import workspace_pool as wp


def _git(cwd: str, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=cwd, check=True, capture_output=True,
    )


def _make_remote_with_branch(root: str, branch: str) -> tuple[str, str]:
    """Build a bare repo with `branch` carrying one tracked file.
    Returns (remote_url, tracked_file_name)."""
    remote = os.path.join(root, "remote.git")
    subprocess.run(["git", "init", "-q", "--bare", remote], check=True)
    work = os.path.join(root, "seed")
    subprocess.run(["git", "clone", "-q", remote, work], check=True,
                   capture_output=True)
    _git(work, "commit", "-q", "--allow-empty", "-m", "base")
    _git(work, "checkout", "-q", "-b", branch)
    with open(os.path.join(work, "delivered.txt"), "w") as fh:
        fh.write("the customer's completed work")
    _git(work, "add", "delivered.txt")
    _git(work, "commit", "-q", "-m", "todo work")
    _git(work, "push", "-q", "origin", branch)
    return remote, "delivered.txt"


def test_reclone_into_empty_dir(tmp_path):
    remote, fname = _make_remote_with_branch(str(tmp_path), "squadcode/x")
    ws = str(tmp_path / "ws")
    assert wp.reclone_from_remote(ws, remote, "squadcode/x") is True
    assert os.path.isdir(os.path.join(ws, ".git"))
    assert os.path.isfile(os.path.join(ws, fname))


def test_reclone_recovers_a_node_modules_husk(tmp_path):
    # The exact incident shape: cleanup_workspace's rmtree could not
    # delete root-owned node_modules, leaving a husk with no .git.
    remote, fname = _make_remote_with_branch(str(tmp_path), "squadcode/x")
    ws = str(tmp_path / "ws")
    os.makedirs(os.path.join(ws, "node_modules", "pkg"))
    with open(os.path.join(ws, "node_modules", "pkg", "index.js"), "w") as fh:
        fh.write("leftover")
    assert not os.path.isdir(os.path.join(ws, ".git"))  # husk: no .git

    assert wp.reclone_from_remote(ws, remote, "squadcode/x") is True
    # Recovered: the committed work is back...
    assert os.path.isdir(os.path.join(ws, ".git"))
    assert os.path.isfile(os.path.join(ws, fname))
    # ...and the gitignored husk junk is left untouched (not deleted).
    assert os.path.isfile(os.path.join(ws, "node_modules", "pkg", "index.js"))


def test_reclone_resets_an_existing_checkout_to_remote(tmp_path):
    # force-path: a workspace that exists but diverged (a failed
    # attempt's local commit) is reset to the remote branch HEAD.
    remote, fname = _make_remote_with_branch(str(tmp_path), "squadcode/x")
    ws = str(tmp_path / "ws")
    assert wp.reclone_from_remote(ws, remote, "squadcode/x") is True
    # Simulate a failed attempt's stray local commit.
    with open(os.path.join(ws, "bad.txt"), "w") as fh:
        fh.write("failed attempt")
    _git(ws, "add", "bad.txt")
    _git(ws, "commit", "-q", "-m", "failed attempt")
    assert os.path.isfile(os.path.join(ws, "bad.txt"))

    # Re-clone again — drops the stray commit, keeps the delivered work.
    assert wp.reclone_from_remote(ws, remote, "squadcode/x") is True
    assert os.path.isfile(os.path.join(ws, fname))
    assert not os.path.isfile(os.path.join(ws, "bad.txt"))


def test_reclone_missing_branch_returns_false(tmp_path):
    remote, _ = _make_remote_with_branch(str(tmp_path), "squadcode/x")
    ws = str(tmp_path / "ws")
    # A branch that was never pushed (genuine first-todo failure).
    assert wp.reclone_from_remote(ws, remote, "squadcode/never-pushed") is False


def test_remote_branch_exists(tmp_path):
    remote, _ = _make_remote_with_branch(str(tmp_path), "squadcode/x")
    assert wp.remote_branch_exists(remote, "squadcode/x") is True
    assert wp.remote_branch_exists(remote, "squadcode/never-pushed") is False


def test_reclone_rejects_blank_args(tmp_path):
    assert wp.reclone_from_remote("", "url", "branch") is False
    assert wp.reclone_from_remote(str(tmp_path / "ws"), "", "branch") is False
    assert wp.reclone_from_remote(str(tmp_path / "ws"), "url", "") is False
