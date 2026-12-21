"""
# ⚠️ DEPRECATED:LEGACY — Uses os.getenv GITHUB_TOKEN pattern. Migrate to identity.github_token.

diff_preview.py — WhatsApp-formatted diff preview before execution.
Shows proposed changes to user and asks for confirmation before deterministic run.
"""
import asyncio
import os
from typing import Optional

from identity.github_token import get_github_token


def _github():
    from github import Github
    return Github(get_github_token())


def _fetch_file_content(full_repo: str, file_path: str, branch: str = "main") -> str:
    """Fetch file content from GitHub (sync — run in executor)."""
    g = _github()
    repo = g.get_repo(full_repo)
    f = repo.get_contents(file_path, ref=branch)
    return f.decoded_content.decode("utf-8")


def _guess_repo(file_path: str, repos: dict) -> Optional[str]:
    """Return repo alias for a file — falls back to single repo if only one."""
    if not repos:
        return None
    if len(repos) == 1:
        return list(repos.keys())[0]
    return None


def _build_diff_preview_sync(proposed_edits: list, repos: dict) -> str:
    """
    Sync: fetches each file from GitHub and builds a WhatsApp diff string.
    Returns an error string if any old_value is not found.
    """
    # Group edits by file path
    edits_by_file: dict[str, list[dict]] = {}
    for edit in proposed_edits:
        fp = edit.get("file", "")
        if fp:
            edits_by_file.setdefault(fp, []).append(edit)

    lines: list[str] = []

    for file_path, file_edits in edits_by_file.items():
        # Resolve repo alias
        repo_alias = file_edits[0].get("repo") or _guess_repo(file_path, repos)
        full_repo = repos.get(repo_alias) if repo_alias else None

        # Fetch file to validate old_values
        file_content: Optional[str] = None
        if full_repo:
            try:
                file_content = _fetch_file_content(full_repo, file_path)
            except Exception as e:
                lines.append(f"❌ Could not read file `{file_path}`: {e}")
                continue

        # File header
        filename = file_path.split("/")[-1]
        lines.append(f"📝 *{filename}*")

        for edit in file_edits:
            old_value = edit.get("old_value", "")
            new_value = edit.get("new_value", "")

            # Verify old_value exists in actual file content
            if file_content is not None and old_value and old_value not in file_content:
                return f"❌ Value not found in file: `{old_value[:50]}`"

            lines.append("─────────────")

            # Find context lines (1 before and 1 after) for a clearer diff
            context_before: Optional[str] = None
            context_after: Optional[str] = None
            line_number: Optional[int] = None
            if file_content and old_value:
                file_lines = file_content.split('\n')
                old_stripped = old_value.strip()
                for i, line in enumerate(file_lines):
                    if old_stripped in line:
                        line_number = i + 1  # 1-indexed
                        if i > 0:
                            context_before = file_lines[i - 1].strip()
                        if i + 1 < len(file_lines):
                            context_after = file_lines[i + 1].strip()
                        break

            # Show file + line number header for this edit
            if line_number:
                lines.append(f"  (line {line_number})")

            # Context before
            if context_before:
                lines.append(f"  {context_before}")

            # The actual change
            lines.append(f"➖ {old_value.strip()}")
            lines.append(f"➕ {new_value.strip()}")

            # Context after
            if context_after:
                lines.append(f"  {context_after}")

        lines.append("─────────────")

    if not lines:
        return "⚠️ No proposed edits to display."

    lines.append("\nContinue execution? ✅ / ❌")
    return "\n".join(lines)


async def preview_diff(proposed_edits: list, repos: dict) -> str:
    """
    Returns WhatsApp-formatted diff of proposed changes.

    proposed_edits: list of {file, old_value, new_value, repo}
    repos: dict mapping alias -> full_repo
           e.g. {"website": "acme-org/website"}

    Runs the sync GitHub fetch inside an asyncio executor so it doesn't
    block the event loop.
    """
    loop = asyncio.get_event_loop()
    result = await loop.run_in_executor(
        None,
        lambda: _build_diff_preview_sync(proposed_edits, repos),
    )
    return result
