"""
deterministic_executor.py
Executes changes directly from proposed_edits without LLM — search & replace only.

Architecture: Local-First
- All file operations use LocalRepoManager
- GitHub API only for PR creation at the end
"""
import os
from typing import Optional

from identity.github_token import get_github_token
from workspace.local_repo import get_manager


def _apply_edits(content: str, edits: list[dict]) -> tuple[str, list[str]]:
    """
    Applies list of edits to content.
    Returns (new_content, list_of_applied_or_errors).
    """
    applied = []
    current = content

    for edit in edits:
        old = edit.get("old_value", "")
        new = edit.get("new_value", "")
        file_ = edit.get("file", "?")

        if not old:
            applied.append(f"⚠️ SKIP {file_}: empty old_value")
            continue

        if old not in current:
            applied.append(f"❌ NOT FOUND in {file_}: `{old[:60]}...`")
            continue

        current = current.replace(old, new, 1)  # replace exactly once
        applied.append(f"✅ {file_}: `{old[:50]}` → `{new[:50]}`")

    return current, applied


def run_deterministic_fix(
    project: dict,
    proposed_edits: list[dict],
    branch_name: str,
    pr_title: str,
    pr_body: str = "",
    base_branch: str = "main",
    project_id: str = "",
    github_token: str = "",
) -> dict:
    """
    Executes proposed_edits using LocalRepoManager (local files).
    GitHub API only used at the end for PR creation.

    Returns {"ok": bool, "pr_url": str, "applied": list, "errors": list}
    """
    repos_map = project.get("repos", {})  # alias → full_repo
    token = github_token or get_github_token()

    # Get or create local repo manager
    mgr = get_manager(project_id or "det_exec", repos_map, token)

    # Group edits by repo
    edits_by_repo: dict[str, list[dict]] = {}
    for edit in proposed_edits:
        repo_alias = edit.get("repo") or _guess_repo(edit.get("file", ""), repos_map)
        if not repo_alias:
            return {"ok": False, "errors": [f"Cannot determine repo for {edit.get('file')}"], "applied": [], "pr_url": None}
        edits_by_repo.setdefault(repo_alias, []).append(edit)

    results = {"ok": True, "pr_url": [], "applied": [], "errors": []}

    for repo_alias, edits in edits_by_repo.items():
        full_repo = repos_map.get(repo_alias)
        if not full_repo:
            results["errors"].append(f"Unknown repo alias: {repo_alias}")
            results["ok"] = False
            continue

        try:
            # Ensure repo is cloned and up-to-date
            mgr.ensure_repo(repo_alias, branch=base_branch, force_pull=True)

            # Create branch locally
            mgr.create_branch(repo_alias, branch_name, base=base_branch)

            # Group edits by file path
            edits_by_file: dict[str, list[dict]] = {}
            for edit in edits:
                edits_by_file.setdefault(edit["file"], []).append(edit)

            # Apply edits locally
            for file_path, file_edits in edits_by_file.items():
                try:
                    content = mgr.read_file(repo_alias, file_path)
                except FileNotFoundError:
                    results["errors"].append(f"❌ File not found: {file_path}")
                    results["ok"] = False
                    continue

                new_content, applied = _apply_edits(content, file_edits)
                results["applied"].extend(applied)

                if any(a.startswith("❌") for a in applied):
                    results["errors"].extend([a for a in applied if a.startswith("❌")])
                    results["ok"] = False
                    continue

                if content == new_content:
                    results["applied"].append(f"⚠️ No changes made to {file_path}")
                    continue

                # Write the changes locally
                mgr.write_file(repo_alias, file_path, new_content)

                # Verify the write
                verify_content = mgr.read_file(repo_alias, file_path)
                for edit in file_edits:
                    old = edit.get("old_value", "")
                    new = edit.get("new_value", "")
                    if old and old in verify_content:
                        results["errors"].append(f"⚠️ Verification failed: old value still in {file_path}")
                        results["ok"] = False
                    elif new and new not in verify_content:
                        results["errors"].append(f"⚠️ Verification failed: new value not in {file_path}")
                        results["ok"] = False
                    else:
                        results["applied"].append(f"✅ Verified: {file_path}")

            if not results["ok"]:
                continue

            # Commit and push
            commit_msg = f"fix: {pr_title[:72]}"
            sha = mgr.commit(repo_alias, commit_msg)
            if sha:
                results["applied"].append(f"✅ Committed: {sha[:8]}")

            # Push to remote
            if mgr.push(repo_alias, branch_name):
                results["applied"].append(f"✅ Pushed to origin/{branch_name}")
            else:
                results["errors"].append(f"❌ Push failed for {repo_alias}")
                results["ok"] = False
                continue

            # Create PR via GitHub API (only API call needed)
            from github import Github
            g = Github(token)
            repo = g.get_repo(full_repo)
            pr = repo.create_pull(
                title=pr_title,
                body=pr_body or f"## Summary\n{pr_title}\n\n## Changes\n" + "\n".join(results["applied"]),
                head=branch_name,
                base=base_branch,
            )
            results["pr_url"].append(pr.html_url)
            results["applied"].append(f"✅ PR created: {pr.html_url}")

        except Exception as e:
            import traceback
            results["errors"].append(f"{repo_alias}: {e}")
            results["ok"] = False
            print(f"[det_exec] ERROR {repo_alias}: {e}\n{traceback.format_exc()}")

    return results


def _guess_repo(file_path: str, repos_map: dict) -> Optional[str]:
    """Guesses repo alias from file path (if not explicitly specified)."""
    if not repos_map:
        return None
    if len(repos_map) == 1:
        return list(repos_map.keys())[0]
    # If single repo in map, use it; otherwise return None (caller must specify)
    return None
