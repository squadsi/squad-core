"""
executor.py — Executes approved actions after approval

Principle: All changed files in a single commit (Git Data API)
instead of making a commit for each file.
"""
import json
import os
import re

from github import Github, GithubException, InputGitTreeElement

from identity.github_token import get_github_token

_gh = None

def get_gh():
    global _gh
    if _gh is None:
        _gh = Github(get_github_token())
    return _gh


def _normalize(text: str) -> str:
    """Normalizes line endings and removes trailing spaces from each line."""
    text = re.sub(r'\r\n', '\n', text)
    text = re.sub(r'\t', '    ', text)           # tabs → 4 spaces
    lines = [line.rstrip() for line in text.split('\n')]
    return '\n'.join(lines)


def _find_and_replace(original: str, old: str, new: str) -> str | None:
    """Tries to find old in original and replace it with new — returns None if failed."""
    idx = original.find(old)
    if idx == -1:
        return None
    return original[:idx] + new + original[idx + len(old):]


def _apply_edit(original: str, old_content: str, new_content: str) -> str | None:
    """
    Applies a safe search-and-replace with 4 levels of tolerance:
    1. Complete literal match
    2. Normalize line endings only
    3. Normalize line endings + trailing spaces
    4. Normalize + strip all indentation (last resort)
    Returns the modified text or None if all attempts failed.
    """
    if not old_content or not old_content.strip():
        return None  # Reject — protection against full file deletion

    # ── Level 1: literal match ──────────────────────────────────────
    result = _find_and_replace(original, old_content, new_content)
    if result is not None:
        return result

    # ── Level 2: normalize line endings only ────────────────────────
    norm_old  = re.sub(r'\r\n', '\n', old_content)
    norm_orig = re.sub(r'\r\n', '\n', original)
    result = _find_and_replace(norm_orig, norm_old, new_content)
    if result is not None:
        return result

    # ── Level 3: normalize + trailing spaces ────────────────────────
    clean_old  = _normalize(old_content)
    clean_orig = _normalize(original)
    result = _find_and_replace(clean_orig, clean_old, _normalize(new_content))
    if result is not None:
        # Return original text with the edit — find the location in the original
        # and replace with the original new_content (unmodified)
        orig_lines  = original.split('\n')
        clean_lines = clean_orig.split('\n')
        old_lines   = clean_old.split('\n')
        # Find the starting position in the clean version
        for i in range(len(clean_lines) - len(old_lines) + 1):
            if clean_lines[i:i+len(old_lines)] == old_lines:
                new_lines = orig_lines[:i] + new_content.split('\n') + orig_lines[i+len(old_lines):]
                return '\n'.join(new_lines)

    # ── Level 4: strip indentation (last resort) ────────────────────
    def strip_indent(text: str) -> str:
        lines = _normalize(text).split('\n')
        stripped = [l.lstrip() for l in lines]
        return '\n'.join(stripped)

    si_old  = strip_indent(old_content)
    si_orig_lines = _normalize(original).split('\n')
    si_old_lines  = strip_indent(old_content).split('\n')

    for i in range(len(si_orig_lines) - len(si_old_lines) + 1):
        window = [l.lstrip() for l in si_orig_lines[i:i+len(si_old_lines)]]
        if window == si_old_lines:
            orig_lines  = original.split('\n')
            new_lines   = orig_lines[:i] + new_content.split('\n') + orig_lines[i+len(si_old_lines):]
            return '\n'.join(new_lines)

    return None  # All attempts failed


def execute_approved_action(request: dict) -> dict:
    """
    Executes the action with a single commit for all files.
    Returns {"ok": bool, "message": str, "pr_url": str | None}

    Branch policy:
    - All commits go to the user's personal branch: user/{phone}
    - Direct push to main is not allowed
    """
    payload = request.get("payload", {})
    action  = request.get("action", "")

    if not payload:
        return {"ok": False, "message": "Request data is missing or invalid"}

    changes_raw = payload.get("changes_json") or payload.get("changes", "{}")
    if isinstance(changes_raw, str):
        try:
            changes = json.loads(changes_raw)
        except Exception:
            return {"ok": False, "message": "Invalid changes format (JSON parse error)"}
    else:
        changes = changes_raw

    repo_name   = changes.get("repo")
    base_branch = changes.get("base_branch", "main")
    files       = changes.get("files", [])
    pr_title    = changes.get("pr_title", f"Fix: {action}")
    pr_body     = changes.get("pr_body", request.get("description", ""))
    # Unified commit message for the entire issue
    _raw_commit_msg = changes.get("commit_message") or f"{action}: {request.get('description', '')[:80]}"
    commit_message  = f"{_raw_commit_msg}\n\nCommitted by Squad 🤖"

    # ── Branch policy: always use user's personal branch ──────────
    from approval.user_branch import user_branch_name
    requester   = request.get("requester", "")
    branch_name = user_branch_name(requester) if requester else changes.get("branch_name")

    # Protect main — nothing goes directly to main
    if branch_name in ("main", "master") or base_branch in ("main", "master") and branch_name in ("main", "master"):
        return {"ok": False, "message": "❌ Direct push to main is not allowed. Use a personal branch."}

    if not repo_name or not branch_name:
        return {"ok": False, "message": "Missing required fields: repo or branch_name"}

    # ── Find the full repo name ─────────────────────────────────────
    from identity.resolver import load_json
    projects  = load_json("projects")
    project   = projects.get(request.get("project_id", ""), {})
    full_repo = project.get("repos", {}).get(repo_name) or repo_name

    try:
        gh   = get_gh()
        repo = gh.get_repo(full_repo)

        # ── 1. Create branch if it doesn't exist (user branch) ─────────────────
        try:
            source = repo.get_branch(base_branch)
            repo.create_git_ref(f"refs/heads/{branch_name}", source.commit.sha)
        except GithubException as e:
            if e.status != 422:  # 422 = already exists — OK
                return {"ok": False, "message": f"Failed to create branch: {e.data}"}

        # ── 2. Prepare all files in memory ─────────────────────────
        branch_ref  = repo.get_git_ref(f"heads/{branch_name}")
        base_commit = repo.get_git_commit(branch_ref.object.sha)
        base_tree   = base_commit.tree

        tree_elements = []
        results       = []
        skipped       = []

        for f in files:
            path      = f.get("path", "")
            content   = f.get("content") or f.get("new_content", "")
            operation = f.get("operation", "edit")
            old_text  = f.get("old_content", "")

            if not path:
                continue

            if operation == "delete":
                # Deleted: tree element with sha=None
                tree_elements.append(
                    InputGitTreeElement(path=path, mode="100644", type="blob", sha=None)
                )
                results.append(f"🗑️ Deleted: {path}")

            elif operation == "create":
                # Create new file
                blob = repo.create_git_blob(content, "utf-8")
                tree_elements.append(
                    InputGitTreeElement(path=path, mode="100644", type="blob", sha=blob.sha)
                )
                results.append(f"➕ Created: {path}")

            else:  # edit — safe search & replace
                try:
                    current  = repo.get_contents(path, ref=branch_name)
                    original = current.decoded_content.decode("utf-8")
                except Exception as e:
                    skipped.append(f"⚠️ Failed to read {path}: {e}")
                    continue

                updated = _apply_edit(original, old_text, content)
                if updated is None:
                    if not old_text or not old_text.strip():
                        skipped.append(f"⚠️ Rejected edit for {path}: old_content is empty (safety guard against full overwrite)")
                    else:
                        skipped.append(f"⚠️ Old content not found in {path}")
                    continue

                blob = repo.create_git_blob(updated, "utf-8")
                tree_elements.append(
                    InputGitTreeElement(path=path, mode="100644", type="blob", sha=blob.sha)
                )
                results.append(f"✏️ Edited: {path}")

        if not tree_elements:
            warn = "\n".join(skipped) if skipped else "No changes"
            return {"ok": False, "message": f"❌ No changes applied:\n{warn}", "pr_url": None}

        # ── 3. Single commit for all files ────────────────────────────
        new_tree   = repo.create_git_tree(tree_elements, base_tree=base_tree)
        new_commit = repo.create_git_commit(
            message=commit_message,
            tree=new_tree,
            parents=[base_commit],
        )
        branch_ref.edit(sha=new_commit.sha, force=False)

        # ── 4. Create PR ───────────────────────────────────────────
        pr_url = None
        try:
            pr = repo.create_pull(
                title=pr_title,
                body=(pr_body +
                      f"\n\n---\n*Squad — request `{request['id']}`*\n"
                      f"> ⚡ **Fixed by Squad** "
                      f"— AI-powered fix via WhatsApp"),
                head=branch_name,
                base=base_branch,
            )
            pr_url = pr.html_url
        except GithubException as e:
            if e.status == 422:
                # PR already exists
                existing = list(repo.get_pulls(state="open", head=f"{repo.owner.login}:{branch_name}"))
                pr_url = existing[0].html_url if existing else None
            else:
                return {
                    "ok": False,
                    "message": f"Changes applied but PR creation failed: {e.data}",
                    "pr_url": None,
                }

        summary = "\n".join(results + skipped)
        return {
            "ok":      True,
            "message": f"✅ Executed ({len(results)} file(s) in one commit):\n{summary}\n\n🔗 PR: {pr_url}",
            "pr_url":  pr_url,
        }

    except Exception as e:
        return {"ok": False, "message": f"❌ Unexpected error: {e}", "pr_url": None}
