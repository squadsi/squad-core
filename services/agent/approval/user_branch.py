"""
user_branch.py — Personal branch management per user

Rules:
- Every user gets a branch: user/{phone}
- All commits go to their personal branch
- No one pushes directly to main
"""
import os
import re

from github import Github, GithubException

from identity.github_token import get_github_token


def get_gh():
    return Github(get_github_token())


def user_branch_name(phone: str) -> str:
    """Returns the personal branch name for a user.
    e.g. → 'user/m1a2b3c4d5e6'
    """
    from pr_lifecycle.pii_guard import member_branch_id  # noqa: PLC0415 — never the phone
    clean = re.sub(r'[^a-zA-Z0-9_-]', '', member_branch_id(phone))
    return f"user/{clean}"


def ensure_user_branch(full_repo: str, phone: str, base: str = "main") -> tuple[bool, str]:
    """
    Creates user/{phone} branch in a repo if it doesn't exist.
    Returns (created: bool, branch_name: str)
    """
    branch = user_branch_name(phone)
    try:
        repo   = get_gh().get_repo(full_repo)
        source = repo.get_branch(base)
        repo.create_git_ref(f"refs/heads/{branch}", source.commit.sha)
        return True, branch
    except GithubException as e:
        if e.status == 422:          # already exists
            return False, branch
        raise
    except Exception:
        raise


def ensure_user_branches_for_projects(phone: str, project_ids: list[str]) -> list[str]:
    """
    Creates user/{phone} in every repo of each project.
    Returns list of result messages.
    """
    from identity.resolver import load_json

    projects = load_json("projects")
    results  = []

    for pid in project_ids:
        proj = projects.get(pid, {})
        if not proj:
            continue
        repos = proj.get("repos", {})
        for repo_name, full_repo in repos.items():
            if not full_repo:
                continue
            try:
                created, branch = ensure_user_branch(full_repo, phone)
                if created:
                    results.append(f"✅ Created `{branch}` in `{repo_name}`")
                else:
                    results.append(f"ℹ️ `{branch}` already exists in `{repo_name}`")
            except Exception as e:
                results.append(f"⚠️ Could not create branch in `{repo_name}`: {e}")

    return results
