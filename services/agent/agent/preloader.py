"""
# ⚠️ DEPRECATED:LEGACY — Uses os.getenv GITHUB_TOKEN pattern. Migrate to identity.github_token.

preloader.py — Loads basic context before the agent starts

Saves tool calls by loading:
1. File structure (top-level) for each repo
2. Key files hints from CLAUDE.md

Instead of the agent asking "what's in the repo?" → it knows from the start.
"""
import os

from github import Github

from identity.github_token import get_github_token

_gh = None
def _get_gh():
    global _gh
    if _gh is None:
        _gh = Github(get_github_token())
    return _gh


def preload_repo_structure(repos: dict, max_depth: int = 2, max_files: int = 60) -> str:
    """
    Gets the file structure for each repo (top-level only).
    Returns a block ready for the system prompt.
    """
    if not repos:
        return ""

    blocks = []
    for repo_name, full_repo in repos.items():
        if repo_name.startswith("__"):
            continue
        try:
            repo = _get_gh().get_repo(full_repo)
            tree = repo.get_git_tree("main", recursive=True)
            paths = [item.path for item in tree.tree
                     if item.type == "blob"
                     and item.path.count("/") < max_depth
                     and not item.path.startswith(".")]
            paths = paths[:max_files]
            if paths:
                blocks.append(f"📦 `{repo_name}` ({full_repo}):\n" +
                               "\n".join(f"  {p}" for p in paths))
        except Exception as e:
            blocks.append(f"📦 `{repo_name}`: (structure unavailable — {e})")

    if not blocks:
        return ""

    return (
        "## 🗂️ Repo Structure (pre-loaded — no need to call list_files/get_file_structure)\n\n"
        + "\n\n".join(blocks)
        + "\n\n> Use search_codebase or read_full_file directly — structure is above."
    )


def classify_complexity(task: str) -> str:
    """
    Classifies the task as fast or deep based on keywords.
    fast: simple edit in a known single file
    deep: complex issue, cascade, or unclear
    """
    task_lower = task.lower()

    # Complexity signals
    deep_signals = [
        "everywhere", "all", "multiple",
        "cascade", "interface", "dto", "base class",
        "refactor", "redesign",
        "why", "root cause",
        "performance", "slow", "optimize",
        "security",
    ]
    for sig in deep_signals:
        if sig in task_lower:
            return "deep"

    # Simplicity signals
    fast_signals = [
        "line", "value", "type",
        "typo", "rename", "name",
        "comment", "message",
        "number", "constant",
    ]
    for sig in fast_signals:
        if sig in task_lower:
            return "fast"

    # Short message → fast
    if len(task.split()) <= 8:
        return "fast"

    return "deep"
