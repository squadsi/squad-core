"""
local_tools.py — Agent tools that operate on local repo clones.

Replaces the old GitHub API-based tools with fast local file operations.
All file reads/writes happen on local disk, not through GitHub API.

Usage:
    tools = build_local_tools(project_id, repos, github_token)
    # tools is a list of @tool decorated functions
"""

from pathlib import Path
from typing import Optional

from langchain_core.tools import tool

from identity.github_token import get_github_token
from workspace.local_repo import get_manager
from workspace.safe_subprocess import safe_run

# Max lines to return in a single read (prevents context overflow)
MAX_LINES = 500
MAX_SEARCH_RESULTS = 30


def build_local_tools(
    project_id: str,
    repos: dict[str, str],
    github_token: str = "",
    tenant_id: str = "",
):
    """
    Build a set of tools that operate on local repo clones.

    Args:
        project_id: Project ID
        repos: Dict of {alias: "owner/repo"}
        github_token: GitHub token for push operations
        tenant_id: Tenant ID (for token lookup if not provided)

    Returns:
        List of tool functions
    """

    # Get or create manager
    token = github_token or _get_token(tenant_id)
    mgr = get_manager(project_id, repos, token)

    # Store metadata for tools that need it
    repo_aliases = list(repos.keys())
    default_repo = repo_aliases[0] if len(repo_aliases) == 1 else None

    # ═══════════════════════════════════════════════════════════════════
    # File Reading Tools
    # ═══════════════════════════════════════════════════════════════════

    # Helper function (not a tool) - used by other tools
    def _read_file_impl(file_path: str, repo: str = "", start_line: int = 0, end_line: int = 0) -> str:
        """Internal implementation for reading files."""
        repo_name = repo or default_repo
        if not repo_name:
            return f"Error: Multiple repos in project. Specify repo: {repo_aliases}"

        if repo_name not in repos:
            return f"Error: Unknown repo '{repo_name}'. Available: {repo_aliases}"

        # Range validation. Founder-observed waste 2026-04-30:
        # the model fired `read_file(start_line=700, end_line=200)`
        # (start > end) which ran without complaint and returned
        # 24 chars — pure burned round. Reject explicitly so the
        # model corrects on the next try.
        if start_line and end_line and start_line > end_line:
            return (
                f"Error: invalid range — start_line={start_line} is greater than "
                f"end_line={end_line}. Pass start_line <= end_line, or set "
                f"start_line=0 to read from the top."
            )
        if start_line < 0 or end_line < 0:
            return (
                f"Error: invalid range — line numbers must be >= 0 "
                f"(got start_line={start_line}, end_line={end_line})."
            )

        try:
            content = mgr.read_file(repo_name, file_path)
            lines = content.splitlines()
            total = len(lines)

            # Apply line range — clamped to file length so a request
            # past EOF returns whatever exists rather than nothing.
            start_idx = max(0, start_line - 1) if start_line > 0 else 0
            if start_idx >= total and total > 0:
                return (
                    f"Error: start_line={start_line} is past end of file "
                    f"({total} lines). Use start_line <= {total} or omit it."
                )
            end_idx = min(end_line, total) if end_line > 0 else total
            if end_idx <= start_idx:
                end_idx = total  # treat 0 / equal as "rest of file"

            # Limit max lines
            if end_idx - start_idx > MAX_LINES:
                end_idx = start_idx + MAX_LINES
                truncated = True
            else:
                truncated = False

            selected = lines[start_idx:end_idx]

            # Format with line numbers
            result = []
            for i, line in enumerate(selected, start=start_idx + 1):
                result.append(f"{i:4d} | {line}")

            output = "\n".join(result)

            if truncated:
                output += f"\n\n[TRUNCATED: Showing lines {start_idx+1}-{end_idx} of {total}. Use start_line/end_line to read more.]"
            elif end_idx < total:
                output += f"\n\n[Lines {start_idx+1}-{end_idx} of {total}]"

            return output

        except FileNotFoundError:
            return f"Error: File not found: {file_path}"
        except Exception as e:
            return f"Error reading file: {str(e)}"

    @tool
    def read_file(file_path: str, repo: str = "", start_line: int = 0, end_line: int = 0) -> str:
        """
        Read a file from the codebase.

        Args:
            file_path: Path to file (e.g. "src/main.py")
            repo: Repo name (optional if project has only one repo)
            start_line: Start line (1-indexed, 0 = from beginning)
            end_line: End line (0 = to end, max 500 lines returned)

        Returns:
            File content with line numbers
        """
        return _read_file_impl(file_path, repo, start_line, end_line)

    @tool
    def read_file_preview(file_path: str, repo: str = "") -> str:
        """
        Read a file with preview (first 500 lines).
        This reads from LOCAL clone (no GitHub API needed).

        Args:
            file_path: Path to file (e.g. "src/main.py")
            repo: Repo name (optional if project has only one repo)

        Returns:
            File content with line numbers
        """
        return _read_file_impl(file_path, repo, 0, MAX_LINES)

    @tool
    def read_full_file(file_path: str, repo: str = "") -> str:
        """
        Read entire file (up to 500 lines).
        This reads from LOCAL clone (no GitHub API needed).

        Args:
            file_path: Path to file
            repo: Repo name (optional if project has only one repo)

        Returns:
            File content with line numbers
        """
        return _read_file_impl(file_path, repo, 0, 0)

    @tool
    def list_directory(path: str = "", repo: str = "") -> str:
        """
        List contents of a directory.

        Args:
            path: Directory path (empty = repo root)
            repo: Repo name (optional if project has only one repo)

        Returns:
            Directory listing with file types and sizes
        """
        repo_name = repo or default_repo
        if not repo_name:
            return f"Error: Multiple repos. Specify repo: {repo_aliases}"

        if repo_name not in repos:
            return f"Error: Unknown repo '{repo_name}'. Available: {repo_aliases}"

        try:
            items = mgr.list_dir(repo_name, path)

            if not items:
                return f"Empty directory: {path or '/'}"

            lines = [f"📁 {path or '/'}\n"]
            for item in items:
                if item["type"] == "dir":
                    lines.append(f"  📂 {item['name']}/")
                else:
                    size = _format_size(item["size"])
                    lines.append(f"  📄 {item['name']} ({size})")

            return "\n".join(lines)

        except FileNotFoundError:
            return f"Error: Directory not found: {path}"
        except Exception as e:
            return f"Error: {str(e)}"

    @tool
    def search_codebase(query: str, repo: str = "", file_pattern: str = "*") -> str:
        """
        Search for text/code patterns in the codebase.
        This searches LOCAL files (no GitHub API needed).

        Args:
            query: Text or regex pattern to search for
            repo: Repo name (optional if project has only one repo)
            file_pattern: File glob pattern (e.g. "*.ts", "*.py")

        Returns:
            Matching lines with file paths and line numbers
        """
        repo_name = repo or default_repo
        if not repo_name:
            return f"Error: Multiple repos. Specify repo: {repo_aliases}"

        if repo_name not in repos:
            return f"Error: Unknown repo '{repo_name}'. Available: {repo_aliases}"

        try:
            matches = mgr.search_files(repo_name, query, file_pattern)
        except Exception:
            matches = []

        # Fallback: search code_index database if local clone not available
        if not matches:
            try:
                from indexer.search import search_indexed_code
                from workspace.search_pattern import index_search  # noqa: PLC0415 — literals of a|b|(?i)x
                db_matches = index_search(search_indexed_code, project_id, repo_name, query, MAX_SEARCH_RESULTS)
                if db_matches:
                    lines = [f"🔍 Found {len(db_matches)} matches for '{query}' (from index):\n"]
                    for m in db_matches[:MAX_SEARCH_RESULTS]:
                        lines.append(f"📄 {m['file']}:{m.get('line', '?')}")
                        lines.append(f"   {m['content']}")
                        lines.append("")
                    return "\n".join(lines)
            except Exception:
                pass

        if not matches:
            return f"No matches found for: {query}"

        lines = [f"🔍 Found {len(matches)} matches for '{query}':\n"]
        for m in matches[:MAX_SEARCH_RESULTS]:
            lines.append(f"📄 {m['file']}:{m['line']}")
            lines.append(f"   {m['content']}")
            lines.append("")

        if len(matches) > MAX_SEARCH_RESULTS:
            lines.append(f"[...and {len(matches) - MAX_SEARCH_RESULTS} more matches]")

        return "\n".join(lines)

    @tool
    def find_files(pattern: str, repo: str = "") -> str:
        """
        Find files by name pattern.

        Args:
            pattern: File name pattern (e.g. "*.component.ts", "controller")
            repo: Repo name (optional if project has only one repo)

        Returns:
            List of matching file paths
        """
        repo_name = repo or default_repo
        if not repo_name:
            return f"Error: Multiple repos. Specify repo: {repo_aliases}"

        if repo_name not in repos:
            return f"Error: Unknown repo '{repo_name}'. Available: {repo_aliases}"

        try:
            repo_path = mgr.ensure_repo(repo_name)

            # Use find command
            result = safe_run(
                ["find", ".", "-type", "f", "-name", f"*{pattern}*"],
                cwd=str(repo_path),
                deadline_seconds=120,
            )

            files = [f.lstrip("./") for f in result.stdout.splitlines() if f and ".git" not in f]

            if not files:
                return f"No files found matching: {pattern}"

            lines = [f"📁 Found {len(files)} files matching '{pattern}':\n"]
            for f in files[:50]:
                lines.append(f"  {f}")

            if len(files) > 50:
                lines.append(f"\n[...and {len(files) - 50} more files]")

            return "\n".join(lines)

        except Exception as e:
            return f"Error: {str(e)}"

    # ═══════════════════════════════════════════════════════════════════
    # File Writing Tools
    # ═══════════════════════════════════════════════════════════════════

    @tool
    def edit_file(file_path: str, old_text: str, new_text: str, repo: str = "") -> str:
        """
        Edit a file by replacing old_text with new_text.
        Use this for precise edits - it finds and replaces exact text.

        Args:
            file_path: Path to the file
            old_text: Exact text to find (must match exactly including whitespace)
            new_text: Replacement text
            repo: Repo name (optional if project has only one repo)

        Returns:
            Success message or error
        """
        repo_name = repo or default_repo
        if not repo_name:
            return f"Error: Multiple repos. Specify repo: {repo_aliases}"

        if repo_name not in repos:
            return f"Error: Unknown repo '{repo_name}'. Available: {repo_aliases}"

        try:
            mgr.edit_file(repo_name, file_path, old_text, new_text)
            return f"✅ Edited {file_path}"
        except FileNotFoundError:
            return f"Error: File not found: {file_path}"
        except ValueError as e:
            return f"Error: {str(e)}"
        except Exception as e:
            return f"Error editing file: {str(e)}"

    @tool
    def write_file(file_path: str, content: str, repo: str = "") -> str:
        """
        Write or create a file with the given content.
        Use edit_file for precise edits; use this for new files or complete rewrites.

        Args:
            file_path: Path to the file
            content: Complete file content
            repo: Repo name (optional if project has only one repo)

        Returns:
            Success message or error
        """
        repo_name = repo or default_repo
        if not repo_name:
            return f"Error: Multiple repos. Specify repo: {repo_aliases}"

        if repo_name not in repos:
            return f"Error: Unknown repo '{repo_name}'. Available: {repo_aliases}"

        try:
            mgr.write_file(repo_name, file_path, content)
            return f"✅ Wrote {file_path}"
        except Exception as e:
            return f"Error writing file: {str(e)}"

    # ═══════════════════════════════════════════════════════════════════
    # Git Operations
    # ═══════════════════════════════════════════════════════════════════

    @tool
    def create_branch(branch_name: str, repo: str = "", base_branch: str = "main") -> str:
        """
        Create a new git branch.

        Args:
            branch_name: Name for the new branch
            repo: Repo name (optional if project has only one repo)
            base_branch: Branch to create from (default: main)

        Returns:
            Success message or error
        """
        repo_name = repo or default_repo
        if not repo_name:
            return f"Error: Multiple repos. Specify repo: {repo_aliases}"

        if repo_name not in repos:
            return f"Error: Unknown repo '{repo_name}'. Available: {repo_aliases}"

        try:
            success = mgr.create_branch(repo_name, branch_name, base_branch)
            if success:
                return f"✅ Created branch '{branch_name}' from '{base_branch}'"
            else:
                return "Error: Failed to create branch"
        except Exception as e:
            return f"Error: {str(e)}"

    @tool
    def commit_changes(message: str, repo: str = "") -> str:
        """
        Commit all current changes.

        Args:
            message: Commit message
            repo: Repo name (optional if project has only one repo)

        Returns:
            Commit SHA or error
        """
        repo_name = repo or default_repo
        if not repo_name:
            return f"Error: Multiple repos. Specify repo: {repo_aliases}"

        if repo_name not in repos:
            return f"Error: Unknown repo '{repo_name}'. Available: {repo_aliases}"

        try:
            sha = mgr.commit(repo_name, message)
            if sha:
                return f"✅ Committed: {sha[:8]}"
            else:
                return "No changes to commit"
        except Exception as e:
            return f"Error: {str(e)}"

    @tool
    def push_changes(repo: str = "", branch: str = "") -> str:
        """
        Push committed changes to GitHub.

        Args:
            repo: Repo name (optional if project has only one repo)
            branch: Branch to push (default: current branch)

        Returns:
            Success message or error
        """
        repo_name = repo or default_repo
        if not repo_name:
            return f"Error: Multiple repos. Specify repo: {repo_aliases}"

        if repo_name not in repos:
            return f"Error: Unknown repo '{repo_name}'. Available: {repo_aliases}"

        try:
            success = mgr.push(repo_name, branch or None)
            if success:
                branch_name = branch or mgr.get_current_branch(repo_name)
                return f"✅ Pushed to origin/{branch_name}"
            else:
                return "Error: Push failed"
        except Exception as e:
            return f"Error: {str(e)}"

    @tool
    def get_diff(repo: str = "") -> str:
        """
        Show current uncommitted changes.

        Args:
            repo: Repo name (optional if project has only one repo)

        Returns:
            Git diff output
        """
        repo_name = repo or default_repo
        if not repo_name:
            return f"Error: Multiple repos. Specify repo: {repo_aliases}"

        if repo_name not in repos:
            return f"Error: Unknown repo '{repo_name}'. Available: {repo_aliases}"

        try:
            diff = mgr.get_diff(repo_name)
            if not diff.strip():
                return "No uncommitted changes"

            # Truncate if too long
            lines = diff.splitlines()
            if len(lines) > 200:
                diff = "\n".join(lines[:200])
                diff += f"\n\n[... truncated, {len(lines) - 200} more lines ...]"

            return diff
        except Exception as e:
            return f"Error: {str(e)}"

    @tool
    def run_command(command: str, repo: str = "", timeout: Optional[int] = None) -> str:
        """
        Run a shell command in the repo directory.
        Use for running tests, builds, or other operations.

        Args:
            command: Shell command to run
            repo: Repo name (optional if project has only one repo)
            timeout: Timeout in seconds (default: 60)

        Returns:
            Command output (stdout + stderr)
        """
        repo_name = repo or default_repo
        if not repo_name:
            return f"Error: Multiple repos. Specify repo: {repo_aliases}"

        if repo_name not in repos:
            return f"Error: Unknown repo '{repo_name}'. Available: {repo_aliases}"

        # Security: block dangerous and write commands (explorer/analyzer are READ-ONLY)
        _cmd_lower = command.lower().strip()
        dangerous = [
            "rm -rf", "rm -r", "rmdir", ":(){", "fork bomb", "dd if=", "> /dev/",
            "git commit", "git push", "git add", "git stash", "git reset",
            "git checkout -b", "git merge", "git rebase", "git tag",
            "git remote -v", "git remote get-url", "cat .git/config",
            ".git/config", "credential",
            "curl ", "wget ", "nc ", "ncat ",  # prevent data exfiltration
        ]
        if any(d in _cmd_lower for d in dangerous):
            return "Error: This command is blocked in read-only mode. Use search/read tools instead."

        try:
            repo_path = mgr.ensure_repo(repo_name)

            result = safe_run(
                command,
                shell=True,
                cwd=str(repo_path),
                deadline_seconds=timeout,
            )

            if result.watchdog_fired:
                return (
                    f"Error: command was killed by the deadlock watchdog "
                    f"(ran past {timeout}s with no progress — likely hung "
                    f"on a pipe or network read). Try a different approach."
                )

            output = result.stdout + result.stderr
            if len(output) > 10000:
                output = output[:10000] + "\n[... truncated ...]"

            # Bash exit code semantics: exit 1 is not always an error
            if result.returncode == 1:
                _first = command.strip().lower().split()[0] if command.strip() else ""
                _exit1_ok = {
                    "grep": "No matches found", "rg": "No matches found",
                    "find": "Some dirs inaccessible", "diff": "Files differ",
                    "test": "Condition false", "[": "Condition false",
                }
                if _first in _exit1_ok:
                    output += f"\n(exit 1: {_exit1_ok[_first]} — not an error)"

            return output or "(no output)"

        except Exception as e:
            return f"Error: {str(e)}"

    @tool
    def download_from_google_drive(drive_url: str, destination: str, repo: str = "") -> str:
        """
        Download a file or video from a Google Drive URL into the repository.

        Use this when the user references a Google Drive link (drive.google.com)
        and wants the file (e.g. a video, image, document) placed in the codebase.

        Handles:
        - Single file links (/file/d/... or ?id=...)
        - Folder links (/drive/folders/...) — downloads all video files found

        Args:
            drive_url:   The Google Drive URL (file or folder)
            destination: Relative path inside the repo where the file should be saved.
                         For a folder, this is the target directory.
                         For a single file, include the filename (e.g. "public/videos/hero.mp4")
            repo:        Repo name (optional if project has only one repo)

        Returns:
            Summary of downloaded files and their repo-relative paths
        """
        repo_name = repo or default_repo
        if not repo_name:
            return f"Error: Multiple repos available. Specify 'repo': {repo_aliases}"

        if repo_name not in repos:
            return f"Error: Unknown repo '{repo_name}'. Available: {repo_aliases}"

        try:
            from integrations.google_drive import parse_drive_url, resolve_and_download
        except ImportError:
            return "Error: Google Drive integration not available. Check integrations/google_drive.py."

        try:
            repo_path = mgr.ensure_repo(repo_name)
            dest_path = repo_path / destination

            # For a single file URL, treat destination as full file path
            url_type, _ = parse_drive_url(drive_url)
            if url_type == "file":
                dest_dir = dest_path.parent
                # Override dest to be the parent dir; the filename comes from Drive metadata
                results = resolve_and_download(drive_url, dest_dir)
                # If destination includes a specific filename, rename
                if results and not dest_path.is_dir() and dest_path.suffix:
                    import shutil
                    shutil.move(results[0]["local_path"], str(dest_path))
                    results[0]["local_path"] = str(dest_path)
            else:
                dest_dir = dest_path
                results = resolve_and_download(drive_url, dest_dir)

            if not results:
                return "No files were downloaded. Check that the Drive URL is accessible (shared publicly)."

            lines = [f"Downloaded {len(results)} file(s) from Google Drive:"]
            for r in results:
                rel = Path(r["local_path"]).relative_to(repo_path)
                kb = r["size_bytes"] / 1024
                lines.append(f"  - {rel}  ({kb:.0f} KB)")
            lines.append("")
            lines.append("Next step: commit these files, then update the code to reference the new path(s).")
            return "\n".join(lines)

        except PermissionError as e:
            return f"Error: {e}"
        except FileNotFoundError as e:
            return f"Error: {e}"
        except ValueError as e:
            return f"Error: {e}"
        except Exception as e:
            return f"Error downloading from Google Drive: {e}"

    # Return all tools — names match github.py for compatibility
    return [
        read_file,
        read_file_preview,
        read_full_file,
        list_directory,
        search_codebase,      # Main search tool (was search_code)
        find_files,
        edit_file,
        write_file,
        create_branch,
        commit_changes,
        push_changes,
        get_diff,
        run_command,
        download_from_google_drive,
    ]


def _get_token(tenant_id: str) -> str:
    """
    Get GitHub token for a tenant.

    Priority:
    1. Tenant-specific token stored in DB (per-workspace GitHub token)
    2. GITHUB_TOKEN env var (simple personal access token)
    3. GitHub App installation token (auto-refreshed, expires every hour)
    """
    if tenant_id:
        try:
            import db
            tenant = db.get_tenant(tenant_id)
            if tenant:
                token = tenant.get("github_token", "")
                if token:
                    return token
        except Exception:
            pass

    env_token = get_github_token()
    if env_token:
        return env_token

    # Fall back to GitHub App installation token (auto-refreshing).
    # This is the correct auth mechanism when GITHUB_TOKEN is not set.
    try:
        from agent.tools.github import _get_github_app_token
        app_token = _get_github_app_token()
        if app_token:
            return app_token
    except Exception:
        pass

    return ""


def _format_size(size: int) -> str:
    """Format file size for display."""
    if size < 1024:
        return f"{size}B"
    elif size < 1024 * 1024:
        return f"{size // 1024}KB"
    else:
        return f"{size // (1024 * 1024)}MB"
