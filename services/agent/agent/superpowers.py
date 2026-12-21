"""superpowers.py — git worktree helpers for isolated experimentation.

Historically this module also held an auto-triggered "skills" + TDD-enforcement
system (DevelopmentPhase / Skill / SKILLS / detect_phase / get_active_skills /
build_skill_prompt / TDDState / check_tdd_compliance / ReviewResult /
build_review_prompt). That system had NO caller anywhere in the pipeline
(import-graph verified 2026-08-04 — every symbol had 0 external references) and
was removed in the harness cleanup. Only the git-worktree helpers below remain
live: they back the behavioral red→green prover (v2/behavioral_redgreen.py) and
agent/core.py.
"""
from workspace.child_env import scrubbed_run as _scrubbed_run


def create_worktree(repo_path: str, branch_name: str) -> tuple[bool, str]:
    """
    Create isolated git worktree for safe experimentation.
    Returns (success, worktree_path_or_error).
    """
    import os
    import subprocess
    import tempfile

    worktree_dir = os.path.join(tempfile.gettempdir(), f"squadcode-wt-{branch_name}")

    try:
        # Create new branch and worktree
        _scrubbed_run(
            ["git", "worktree", "add", "-b", branch_name, worktree_dir],
            cwd=repo_path,
            capture_output=True,
            check=True,
        )
        return True, worktree_dir
    except subprocess.CalledProcessError as e:
        return False, f"Failed to create worktree: {e.stderr.decode()}"


def cleanup_worktree(repo_path: str, worktree_path: str) -> bool:
    """Remove worktree after use."""
    import subprocess

    try:
        _scrubbed_run(
            ["git", "worktree", "remove", worktree_path],
            cwd=repo_path,
            capture_output=True,
            check=True,
        )
        return True
    except subprocess.CalledProcessError:
        return False
