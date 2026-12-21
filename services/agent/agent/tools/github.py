import os
import time

from github import Github, GithubException
from langchain_core.tools import tool

from identity.github_app_key import get_github_app_private_key
from identity.github_token import get_github_token

try:
    from reliability.circuit_breaker import github_circuit
    from reliability.retry import retry_transient
except ImportError:
    def retry_transient(func=None, **kwargs):
        return func if func is not None else (lambda f: f)
    github_circuit = lambda f: f

_gh = None
_gh_app_token = None
_gh_app_token_expires = 0

@retry_transient(attempts=3, min_wait=2.0, max_wait=15.0)
def _get_github_app_token():
    """
    Generate an installation token using GitHub App credentials.
    Falls back to this when GITHUB_TOKEN is not set.
    """
    global _gh_app_token, _gh_app_token_expires

    # Return cached token if still valid (with 5 min buffer)
    if _gh_app_token and time.time() < _gh_app_token_expires - 300:
        return _gh_app_token

    app_id = os.getenv("GITHUB_APP_ID")
    private_key = get_github_app_private_key()

    if not app_id or not private_key:
        return None

    try:
        import jwt

        # Create JWT for GitHub App
        now = int(time.time())
        payload = {
            "iat": now - 60,  # issued 60 seconds ago
            "exp": now + 600,  # expires in 10 minutes
            "iss": app_id,
        }

        encoded_jwt = jwt.encode(payload, private_key, algorithm="RS256")

        # Use JWT to get installation access token
        import requests
        headers = {
            "Authorization": f"Bearer {encoded_jwt}",
            "Accept": "application/vnd.github+json",
        }

        # Get installations
        resp = requests.get("https://api.github.com/app/installations", headers=headers)
        if resp.status_code != 200:
            print(f"[github] Failed to get installations: {resp.status_code}")
            return None

        installations = resp.json()
        if not installations:
            print("[github] No installations found for GitHub App")
            return None

        # Get token for first installation
        installation_id = installations[0]["id"]
        token_resp = requests.post(
            f"https://api.github.com/app/installations/{installation_id}/access_tokens",
            headers=headers,
        )

        if token_resp.status_code != 201:
            print(f"[github] Failed to get installation token: {token_resp.status_code}")
            return None

        token_data = token_resp.json()
        _gh_app_token = token_data["token"]
        # Parse expiration (ISO format)
        from datetime import datetime
        exp_str = token_data.get("expires_at", "")
        if exp_str:
            _gh_app_token_expires = datetime.fromisoformat(exp_str.replace("Z", "+00:00")).timestamp()
        else:
            _gh_app_token_expires = time.time() + 3600  # Default 1 hour

        print(f"[github] Generated GitHub App installation token (expires in {(_gh_app_token_expires - time.time()) / 60:.0f} min)")
        return _gh_app_token

    except ImportError:
        print("[github] PyJWT not installed, cannot use GitHub App auth")
        return None
    except Exception as e:
        print(f"[github] GitHub App auth error: {e}")
        return None


def get_gh():
    """Get GitHub client, using token or App auth."""
    global _gh
    if _gh is None:
        token = get_github_token()

        # If no token, try GitHub App auth
        if not token:
            token = _get_github_app_token()

        if not token:
            print("[github] WARNING: No GITHUB_TOKEN and GitHub App auth failed")
            # Return client without auth (limited to public repos, 60 req/hour)
            _gh = Github()
        else:
            _gh = Github(token)
    return _gh

def make_github_tools(allowed_repos: dict, project_id: str = ""):
    """Builds the tools based on allowed repos for the project"""
    # Inject project_id in the repos dict (hidden key)
    allowed_repos = {**allowed_repos, "__project_id__": project_id}

    # ── READ TOOLS ────────────────────────────────────────────────────

    @tool
    def list_repos() -> str:
        """Lists available repos in this project"""
        return "\n".join([
            f"- {name}: {repo}"
            for name, repo in allowed_repos.items()
            if not name.startswith("__")
        ])

    @tool
    def list_branches(repo_name: str) -> str:
        """Lists all branches in the repo"""
        if repo_name not in allowed_repos:
            return f"❌ Repo '{repo_name}' not found in this project"
        try:
            repo = get_gh().get_repo(allowed_repos[repo_name])
            branches = list(repo.get_branches())
            return "\n".join([f"- {b.name}" for b in branches]) or "No branches found"
        except Exception as e:
            return f"❌ Error: {e}"

    MAX_FILE_LINES  = 150    # Full read_file limit (truncates after)
    FULL_FILE_LIMIT = 800    # read_full_file limit (warns but continues after)
    CHUNK_SIZE      = 60     # Default chunk size for read_file_chunk

    @tool
    def read_file(repo_name: str, file_path: str, branch: str = "main") -> str:
        """
        Reads file content. For large files (>150 lines) reads first 150 lines only.
        Use read_file_chunk to read specific line range.
        Use read_full_file to read entire file without truncation (up to 800 lines).
        """
        if repo_name not in allowed_repos:
            return f"❌ Repo '{repo_name}' not found in this project"
        try:
            repo    = get_gh().get_repo(allowed_repos[repo_name])
            content = repo.get_contents(file_path, ref=branch)
            text    = content.decoded_content.decode("utf-8")
            lines   = text.splitlines()

            if len(lines) <= MAX_FILE_LINES:
                return text

            # Large file — read first 150 lines and add warning
            truncated = "\n".join(lines[:MAX_FILE_LINES])
            return (
                f"{truncated}\n\n"
                f"⚠️ [File truncated: showing lines 1-{MAX_FILE_LINES} of {len(lines)}. "
                f"Use read_full_file(repo_name='{repo_name}', file_path='{file_path}') to read the entire file, "
                f"or read_file_chunk(repo_name='{repo_name}', file_path='{file_path}', "
                f"start_line=N, end_line=M) to read specific sections.]"
            )
        except Exception as e:
            return f"❌ Error: {e}"

    @tool
    def read_full_file(repo_name: str, file_path: str, branch: str = "main") -> str:
        """
        Reads the entire file without truncation — up to 800 lines.
        Use this tool before any edit to understand the full context.
        For very large files (>800 lines) use read_file_chunk.

        When to use:
        - Before edit_file to understand the full file
        - When you need full context for a function or class
        - When read_file gives you a truncation warning
        """
        return read_file_preview(repo_name, file_path, branch)

    @tool
    def read_file_preview(repo_name: str, file_path: str, branch: str = "main") -> str:
        """
        Reads the file with clear metadata about truncation — up to 800 lines.
        Returns TRUNCATED indicator at end of file if it's large.
        Use read_file_chunk to read the rest if TRUNCATED: true.

        When to use:
        - Before edit_file — must read the file first
        - To verify current values before proposing an edit
        - IMPORTANT: If TRUNCATED: true appears → add file to missing_reads in EVIDENCE_JSON
        """
        if repo_name not in allowed_repos:
            return f"❌ Repo '{repo_name}' not found in this project"
        try:
            repo    = get_gh().get_repo(allowed_repos[repo_name])
            content = repo.get_contents(file_path, ref=branch)
            text    = content.decoded_content.decode("utf-8")
            lines   = text.splitlines()
            total   = len(lines)

            if total <= FULL_FILE_LIMIT:
                header = f"📄 {file_path} ({total} lines, branch: {branch}):\n"
                numbered = "\n".join(f"{i+1:4d}│ {ln}" for i, ln in enumerate(lines))
                return header + numbered + f"\n<!-- TRUNCATED: false, TOTAL_LINES: {total} -->"

            # Large file — read first 800 lines + truncation marker
            numbered = "\n".join(f"{i+1:4d}│ {ln}" for i, ln in enumerate(lines[:FULL_FILE_LIMIT]))
            return (
                f"📄 {file_path} (lines 1-{FULL_FILE_LIMIT} of {total}, branch: {branch}):\n"
                f"{numbered}\n\n"
                f"⚠️ Large file — use read_file_chunk to read remaining sections.\n"
                f"<!-- TRUNCATED: true, NEXT_START_LINE: {FULL_FILE_LIMIT+1}, TOTAL_LINES: {total} -->"
            )
        except Exception as e:
            return f"❌ Error: {e}"

    @tool
    def read_file_chunk(repo_name: str, file_path: str, start_line: int,
                        end_line: int = 0, branch: str = "main") -> str:
        """
        Reads a specific range of lines from a file (context-efficient).
        start_line: Line number (1-indexed)
        end_line:   Last line number (0 = start_line + 60)
        Faster and more context-efficient than reading the entire file.
        """
        if repo_name not in allowed_repos:
            return f"❌ Repo '{repo_name}' not found in this project"
        try:
            repo    = get_gh().get_repo(allowed_repos[repo_name])
            content = repo.get_contents(file_path, ref=branch)
            lines   = content.decoded_content.decode("utf-8").splitlines()
            total   = len(lines)

            s = max(0, start_line - 1)
            e = min(total, end_line if end_line > 0 else s + CHUNK_SIZE)

            chunk   = lines[s:e]
            header  = f"📄 {file_path} (lines {s+1}–{e} of {total}):\n"
            return header + "\n".join(f"{s+i+1:4d}│ {ln}" for i, ln in enumerate(chunk))
        except Exception as e:
            return f"❌ Error: {e}"

    @tool
    def list_files(repo_name: str, path: str = "", branch: str = "main") -> str:
        """Lists files in a directory"""
        if repo_name not in allowed_repos:
            return f"❌ Repo '{repo_name}' not found"
        try:
            repo = get_gh().get_repo(allowed_repos[repo_name])
            contents = repo.get_contents(path, ref=branch)
            return "\n".join([f.path for f in contents])
        except Exception as e:
            return f"❌ Error: {e}"

    @tool
    def search_code(repo_name: str, query: str) -> str:
        """Searches for code in the repo"""
        if repo_name not in allowed_repos:
            return f"❌ Repo '{repo_name}' not found"
        try:
            full_repo = allowed_repos[repo_name]
            results = get_gh().search_code(f"{query} repo:{full_repo}")
            items = list(results[:5])
            if not items:
                return "No results found"
            return "\n".join([f"- {i.path}: {i.html_url}" for i in items])
        except Exception as e:
            return f"❌ Error: {e}"

    @tool
    def get_recent_commits(repo_name: str, branch: str = "main", limit: int = 5) -> str:
        """Shows recent commits in the repo"""
        if repo_name not in allowed_repos:
            return f"❌ Repo '{repo_name}' not found"
        try:
            repo = get_gh().get_repo(allowed_repos[repo_name])
            commits = list(repo.get_commits(sha=branch)[:limit])
            return "\n".join([f"- {c.sha[:7]}: {c.commit.message[:80]}" for c in commits])
        except Exception as e:
            return f"❌ Error: {e}"

    @tool
    def get_diff(repo_name: str, head_branch: str, base_branch: str = "main") -> str:
        """Shows the diff between two branches"""
        if repo_name not in allowed_repos:
            return f"❌ Repo '{repo_name}' not found"
        try:
            repo = get_gh().get_repo(allowed_repos[repo_name])
            comparison = repo.compare(base_branch, head_branch)
            lines = []
            for f in comparison.files[:10]:  # First 10 files only
                lines.append(f"\n📄 {f.filename} (+{f.additions} / -{f.deletions})")
                if f.patch:
                    # First 30 lines of the patch
                    patch_lines = f.patch.split("\n")[:30]
                    lines.append("\n".join(patch_lines))
            return "\n".join(lines) if lines else "No changes"
        except Exception as e:
            return f"❌ Error: {e}"

    @tool
    def get_open_prs(repo_name: str) -> str:
        """Shows open Pull Requests"""
        if repo_name not in allowed_repos:
            return f"❌ Repo '{repo_name}' not found"
        try:
            repo = get_gh().get_repo(allowed_repos[repo_name])
            prs = list(repo.get_pulls(state="open"))
            if not prs:
                return "No open PRs"
            return "\n".join([f"- PR#{p.number}: {p.title} (by {p.user.login}) [{p.head.ref} → {p.base.ref}]" for p in prs])
        except Exception as e:
            return f"❌ Error: {e}"

    @tool
    def get_file_structure(repo_name: str, max_depth: int = 3) -> str:
        """Shows the complete file structure of the repo (useful for understanding the project)"""
        if repo_name not in allowed_repos:
            return f"❌ Repo '{repo_name}' not found"
        try:
            repo = get_gh().get_repo(allowed_repos[repo_name])
            tree = repo.get_git_tree("main", recursive=True)
            paths = [item.path for item in tree.tree if item.type == "blob"]
            # Filter by depth
            filtered = [p for p in paths if p.count("/") < max_depth]
            return "\n".join(filtered[:100]) or "Repo is empty"
        except Exception as e:
            return f"❌ Error: {e}"

    # ── WRITE TOOLS ───────────────────────────────────────────────────
    # Note: These tools execute directly — use request_approval before them

    @tool
    def create_branch(repo_name: str, branch_name: str, from_branch: str = "main") -> str:
        """Creates a new branch from an existing branch"""
        if repo_name not in allowed_repos:
            return f"❌ Repo '{repo_name}' not found"
        try:
            repo = get_gh().get_repo(allowed_repos[repo_name])
            source = repo.get_branch(from_branch)
            repo.create_git_ref(f"refs/heads/{branch_name}", source.commit.sha)
            return f"✅ Created branch '{branch_name}' from '{from_branch}'"
        except GithubException as e:
            if e.status == 422:
                return f"⚠️ Branch '{branch_name}' already exists"
            return f"❌ Error: {e}"
        except Exception as e:
            return f"❌ Error: {e}"

    @tool
    def edit_file(
        repo_name: str,
        file_path: str,
        old_content: str,
        new_content: str,
        commit_message: str,
        branch: str,
    ) -> str:
        """
        Edits a specific part of an existing file (search & replace — safe).

        old_content: The old text you want to replace (must exist in the file)
        new_content: The new text that will replace it

        Do not put the entire file content — only the part you want to change.
        If you want to change an entire function, put its complete signature in old_content.
        """
        if repo_name not in allowed_repos:
            return f"❌ Repo '{repo_name}' not found"
        if not old_content or not old_content.strip():
            return "❌ old_content is empty — you must specify the old text to replace"
        try:
            repo = get_gh().get_repo(allowed_repos[repo_name])
            current = repo.get_contents(file_path, ref=branch)
            original = current.decoded_content.decode("utf-8")

            # Check if the old text exists
            if old_content not in original:
                # Try with ignore whitespace differences
                import re
                norm_old = re.sub(r'\r\n', '\n', old_content).strip()
                norm_orig = re.sub(r'\r\n', '\n', original)
                if norm_old not in norm_orig:
                    return (
                        f"❌ Old text not found in file.\n"
                        f"First 100 chars of old_content: {old_content[:100]!r}\n"
                        f"Use read_file_chunk to read the correct part first."
                    )
                updated = norm_orig.replace(norm_old, new_content, 1)
            else:
                updated = original.replace(old_content, new_content, 1)

            if updated == original:
                return "⚠️ Nothing changed — old_content exists but new_content is identical"

            _signed_commit_msg = f"{commit_message}\n\nCommitted by Squad 🤖"
            repo.update_file(
                path=file_path,
                message=_signed_commit_msg,
                content=updated,
                sha=current.sha,
                branch=branch,
            )
            lines_before = original.count('\n') + 1
            lines_after  = updated.count('\n') + 1

            # ── Post-edit verification: read the edited part to verify ──
            try:
                # Calculate edit position in updated file
                updated_lines = updated.splitlines()
                new_lines     = new_content.splitlines()
                # Find first line of new_content in updated file
                first_new_line = new_lines[0].strip() if new_lines else ""
                edit_line = 1
                for i, ln in enumerate(updated_lines):
                    if first_new_line and first_new_line in ln:
                        edit_line = i + 1
                        break

                # Show +-8 lines around the edit
                start = max(1, edit_line - 3)
                end   = min(lines_after, edit_line + len(new_lines) + 5)
                snippet_lines = updated_lines[start-1:end]
                snippet = "\n".join(f"{start+i:4d}│ {ln}" for i, ln in enumerate(snippet_lines))

                return (
                    f"✅ Edited '{file_path}' on branch '{branch}'\n"
                    f"Lines: {lines_before} → {lines_after}\n\n"
                    f"🔍 Edit verification (lines {start}-{end}):\n"
                    f"{snippet}"
                )
            except Exception:
                # If verification fails, return success without it
                return (
                    f"✅ Edited '{file_path}' on branch '{branch}'\n"
                    f"Lines: {lines_before} → {lines_after}"
                )
        except Exception as e:
            return f"❌ Error: {e}"

    @tool
    def create_file(
        repo_name: str,
        file_path: str,
        content: str,
        commit_message: str,
        branch: str,
    ) -> str:
        """Creates a new file on a specific branch"""
        if repo_name not in allowed_repos:
            return f"❌ Repo '{repo_name}' not found"
        try:
            repo = get_gh().get_repo(allowed_repos[repo_name])
            repo.create_file(
                path=file_path,
                message=commit_message,
                content=content,
                branch=branch,
            )
            return f"✅ Created '{file_path}' on branch '{branch}'"
        except Exception as e:
            return f"❌ Error: {e}"

    @tool
    def delete_file(
        repo_name: str,
        file_path: str,
        commit_message: str,
        branch: str,
    ) -> str:
        """Deletes a file from a specific branch"""
        if repo_name not in allowed_repos:
            return f"❌ Repo '{repo_name}' not found"
        try:
            repo = get_gh().get_repo(allowed_repos[repo_name])
            current = repo.get_contents(file_path, ref=branch)
            repo.delete_file(
                path=file_path,
                message=commit_message,
                sha=current.sha,
                branch=branch,
            )
            return f"✅ Deleted '{file_path}' from branch '{branch}'"
        except Exception as e:
            return f"❌ Error: {e}"

    # ── Watermark added to every SquadCode PR ────────────────────────
    _WATERMARK = (
        "\n\n---\n"
        "> ⚡ **Fixed by Squad** "
        "— AI-powered fix via WhatsApp"
    )

    @tool
    def create_pr(
        repo_name: str,
        title: str,
        body: str,
        head_branch: str,
        base_branch: str = "main",
    ) -> str:
        """Creates a Pull Request"""
        if repo_name not in allowed_repos:
            return f"❌ Repo '{repo_name}' not found"
        try:
            repo = get_gh().get_repo(allowed_repos[repo_name])
            pr = repo.create_pull(
                title=title,
                body=body + _WATERMARK,
                head=head_branch,
                base=base_branch,
            )
            return f"✅ Opened PR #{pr.number}: {pr.html_url}"
        except GithubException as e:
            if e.status == 422:
                # PR already exists — fetch and return its URL
                try:
                    repo = get_gh().get_repo(allowed_repos[repo_name])
                    existing = list(repo.get_pulls(state="open", head=f"{repo.owner.login}:{head_branch}"))
                    if existing:
                        pr = existing[0]
                        return f"✅ PR already open: {pr.html_url}"
                    # Check closed/merged PRs too
                    closed = list(repo.get_pulls(state="closed", head=f"{repo.owner.login}:{head_branch}"))
                    if closed:
                        pr = closed[0]
                        return f"✅ PR #{pr.number} ({pr.state}): {pr.html_url}"
                except Exception:
                    pass
                return f"⚠️ A pull request already exists for branch `{head_branch}`. The PR has already been created for these changes."
            return f"❌ Error: {e}"
        except Exception as e:
            return f"❌ Error: {e}"

    @tool
    def merge_pr(repo_name: str, pr_number: int, merge_method: str = "squash") -> str:
        """Merges a Pull Request (squash/merge/rebase)"""
        if repo_name not in allowed_repos:
            return f"❌ Repo '{repo_name}' not found"
        try:
            repo = get_gh().get_repo(allowed_repos[repo_name])
            pr = repo.get_pull(pr_number)
            if pr.merged:
                return f"⚠️ PR #{pr_number} already merged"
            if not pr.mergeable:
                return f"❌ PR #{pr_number} has conflicts — you need to resolve them first"
            # Never auto-merge sensitive deploy/CI/infra files (2026-09-08 incident) —
            # not even when a super-admin requested them: a human merges on GitHub.
            from security.superadmin_deploy import log_merge_blocked, sensitive_in_files
            _sens = sensitive_in_files(pr.get_files())
            if _sens:
                log_merge_blocked(allowed_repos[repo_name], pr_number, _sens, via="agent_merge_pr_tool")
                return (f"❌ PR #{pr_number} touches deploy/CI/infra files ({', '.join(_sens[:5])}) — "
                        f"not auto-merging; a human must review and merge it on GitHub")
            pr.merge(merge_method=merge_method)
            return f"✅ Merged PR #{pr_number}"
        except Exception as e:
            return f"❌ Error: {e}"

    # ── CASCADE ANALYSIS ─────────────────────────────────────────────

    @tool
    def find_usages(symbol: str, repo_name: str = "", branch: str = "main") -> str:
        """
        Cascade Analysis — searches for all places that use a specific function/class/DTO/interface.
        Use before any modification to shared code to know what will be affected.

        symbol: Name of the function or class or DTO (e.g.: "GetCertificateReport", "UserDto", "IAuthService")
        repo_name: Repo name (optional — searches all if empty)

        Returns: List of files + line numbers that use the symbol
        """
        try:
            gh = get_gh()
            repos_to_search = {}
            if repo_name and repo_name in allowed_repos:
                repos_to_search[repo_name] = allowed_repos[repo_name]
            else:
                repos_to_search = {k: v for k, v in allowed_repos.items() if not k.startswith("__")}

            all_results = []
            for rname, full_repo in repos_to_search.items():
                try:
                    repo = gh.get_repo(full_repo)
                    # Use GitHub Code Search
                    results = gh.search_code(f'"{symbol}" repo:{full_repo}')
                    items = list(results[:15])
                    if items:
                        all_results.append(f"📦 {rname} ({full_repo}):")
                        for item in items:
                            # Read the file and find exact line
                            try:
                                content = repo.get_contents(item.path, ref=branch)
                                lines = content.decoded_content.decode("utf-8").splitlines()
                                matched_lines = []
                                for i, line in enumerate(lines):
                                    if symbol in line:
                                        matched_lines.append(f"  Line {i+1}: {line.strip()[:120]}")
                                if matched_lines:
                                    all_results.append(f"  📄 {item.path}:")
                                    all_results.extend(matched_lines[:5])
                                else:
                                    all_results.append(f"  📄 {item.path}")
                            except Exception:
                                all_results.append(f"  📄 {item.path}")
                except Exception as e:
                    all_results.append(f"⚠️ {rname}: search error — {e}")

            if not all_results:
                return f"✅ No usages found for `{symbol}` — safe to modify without cascade risk."
            return "\n".join(all_results)
        except Exception as e:
            return f"❌ Error in cascade analysis: {e}"

    # ── SMART SEARCH (uses codebase index) ───────────────────────────

    @tool
    def search_codebase(query: str, repo_name: str = "") -> str:
        """
        Searches the indexed codebase intelligently (BM25 ranking).
        Much better than search_code — understands context and returns useful snippets.
        Use this tool first before read_file for any code search.

        query: What you're searching for in Arabic or English (e.g.: "login function", "password validation")
        repo_name: Repo name (optional — searches all if not specified)
        """
        # PROJECT_ID injected from closure
        try:
            from indexer.search import search_formatted
            # Extract project_id from context — stored in allowed_repos as metadata
            proj_id = allowed_repos.get("__project_id__", "")
            if not proj_id:
                return "⚠️ No project_id — make sure the project is indexed"
            tenant_id = allowed_repos.get("__tenant_id__", "")
            return search_formatted(proj_id, query, repo_name or None, limit=8, tenant_id=tenant_id)
        except Exception as e:
            return f"❌ Search error: {e}"

    # ── APPROVAL TOOL ─────────────────────────────────────────────────

    @tool
    def request_approval(
        action: str,
        description: str,
        changes_json: str,
    ) -> str:
        """
        Request approval before executing any code change.
        You must always use this tool before create_branch or edit_file or create_pr or merge_pr.

        action: Short description (e.g.: "fix_bug", "create_feature", "update_config")
        description: Detailed explanation of the requested change
        changes_json: JSON string containing change details:
          {
            "repo": "repo_name",
            "branch_name": "fix/...",
            "base_branch": "main",
            "files": [
              {"path": "...", "old_content": "exact text to replace (required for edit)", "content": "new text", "operation": "edit|create|delete"}
            ],
            "pr_title": "...",
            "pr_body": "..."
          }
        """
        # This tool is intercepted by main.py and doesn't execute directly here
        # Response here is just a fallback if not intercepted
        return f"APPROVAL_REQUESTED::{action}::{description}::{changes_json}"

    # ── CI / GitHub Actions tools ─────────────────────────────────────

    @tool
    def check_ci_setup(repo_name: str) -> str:
        """
        Checks if the repo has GitHub Actions workflow.
        Returns: "ci_exists" or "ci_missing" with details.
        """
        try:
            gh   = get_gh()
            repo = gh.get_repo(allowed_repos.get(repo_name, repo_name))

            # Check for .github/workflows/
            try:
                contents = repo.get_contents(".github/workflows")
                files = [c.name for c in contents] if isinstance(contents, list) else [contents.name]
                yml_files = [f for f in files if f.endswith((".yml", ".yaml"))]
                if yml_files:
                    return f"ci_exists: Found {len(yml_files)} workflow(s): {', '.join(yml_files)}"
                return "ci_missing: .github/workflows/ exists but no YAML files found"
            except Exception:
                return "ci_missing: No .github/workflows/ directory found"
        except Exception as e:
            return f"❌ Error checking CI: {e}"

    @tool
    def setup_ci_workflow(repo_name: str) -> str:
        """
        Auto-detects project type and creates appropriate GitHub Actions workflow.
        Returns confirmation of the workflow created and the PR opened.

        CRITICAL — APPROVAL REQUIRED:
        This tool modifies CI/CD infrastructure. You MUST call request_approval FIRST
        before calling setup_ci_workflow. Never call it directly without prior approval.
        Risk level: CRITICAL (Tier 3 — same as auth/billing changes).
        """
        # ── Programmatic approval guard ────────────────────────────────────
        # Check approvals DB for a recent CI-related approved/pending record
        try:
            import json as _json
            import sqlite3 as _sq
            import time as _time
            _db_path = os.path.expanduser("~/.squadcode/data/approvals.db")
            _conn = _sq.connect(_db_path)
            _now  = _time.time()
            _rows = _conn.execute(
                "SELECT payload, status, created_at FROM approvals "
                "WHERE created_at > ? ORDER BY created_at DESC LIMIT 20",
                (_now - 600,)  # last 10 minutes
            ).fetchall()
            _conn.close()
            _ci_approved = False
            for _row in _rows:
                try:
                    _p = _json.loads(_row[0] or "{}")
                    _action = str(_p.get("action", "")).lower()
                    _status = str(_row[1] or "").lower()
                    if ("ci" in _action or "workflow" in _action) and _status in ("approved", "pending"):
                        _ci_approved = True
                        break
                except Exception:
                    pass
            if not _ci_approved:
                return (
                    "❌ setup_ci_workflow requires prior approval.\n"
                    "Call request_approval first with action='setup CI workflow for <repo>', "
                    "then wait for human approval before calling this tool."
                )
        except Exception as _guard_err:
            print(f"[setup_ci_workflow] approval guard check error: {_guard_err}")
            # If DB check fails, block by default (fail-safe)
            return (
                "❌ setup_ci_workflow: could not verify approval status. "
                "Please use request_approval first."
            )

        try:
            from agent.ci.workflow_generator import detect_project_type, get_workflow_path

            gh       = get_gh()
            full_repo = allowed_repos.get(repo_name, repo_name)
            repo     = gh.get_repo(full_repo)

            # 1. Check if CI exists
            try:
                existing = repo.get_contents(".github/workflows")
                files = [c.name for c in existing] if isinstance(existing, list) else [existing.name]
                yml_files = [f for f in files if f.endswith((".yml", ".yaml"))]
                if yml_files:
                    return f"✅ CI already exists: {', '.join(yml_files)} — no action needed."
            except Exception:
                pass

            # 2. Detect project type from repo files
            try:
                all_files = []
                def _walk(path=""):
                    try:
                        contents = repo.get_contents(path)
                        items = contents if isinstance(contents, list) else [contents]
                        for item in items:
                            if item.type == "dir" and not item.path.startswith("."):
                                _walk(item.path)
                            else:
                                all_files.append(item.path)
                    except Exception:
                        pass
                _walk()
                project_type = detect_project_type(all_files)
            except Exception:
                from agent.ci.workflow_generator import ProjectType, _generic_workflow
                project_type = ProjectType("generic", _generic_workflow(), "fallback")

            # 3. Create branch to place the workflow
            default_branch = repo.default_branch
            ci_branch = __import__("branding").branch("add-ci-workflow")

            try:
                sha = repo.get_branch(default_branch).commit.sha
                repo.create_git_ref(ref=f"refs/heads/{ci_branch}", sha=sha)
            except Exception:
                # Branch already exists — update it
                pass

            # 4. Create the workflow file
            workflow_path = get_workflow_path()
            workflow_yaml = project_type.workflow_yaml

            try:
                # Check if file exists on ci_branch
                existing_file = repo.get_contents(workflow_path, ref=ci_branch)
                repo.update_file(
                    path=workflow_path,
                    message="ci: update Squad CI workflow",
                    content=workflow_yaml,
                    sha=existing_file.sha,
                    branch=ci_branch
                )
            except Exception:
                repo.create_file(
                    path=workflow_path,
                    message="ci: add Squad CI workflow",
                    content=workflow_yaml,
                    branch=ci_branch
                )

            # 5. Open PR
            try:
                pr = repo.create_pull(
                    title="🤖 Add Squad CI Workflow",
                    body=(
                        f"## Squad CI Setup\n\n"
                        f"Auto-generated GitHub Actions workflow.\n\n"
                        f"**Detected project type:** `{project_type.name}`\n"
                        f"**Detected by:** `{project_type.detected_by}`\n\n"
                        f"### What this does\n"
                        f"- Runs tests automatically on every fix branch\n"
                        f"- Reports ✅/❌ results directly to WhatsApp\n"
                        f"- Provides L2 proof for every Squad fix\n\n"
                        f"**Merge this PR to activate CI for your project.**"
                    ),
                    head=ci_branch,
                    base=default_branch
                )
                return (
                    f"✅ CI workflow created!\n"
                    f"Type: {project_type.name} (detected from: {project_type.detected_by})\n"
                    f"PR: {pr.html_url}\n"
                    f"Merge this PR to activate automatic test runs on every fix."
                )
            except Exception as e:
                return (
                    f"✅ Workflow file created on branch `{ci_branch}`\n"
                    f"Type: {project_type.name}\n"
                    f"Note: Could not open PR automatically: {e}\n"
                    f"Please open a PR from `{ci_branch}` to `{default_branch}` manually."
                )

        except Exception as e:
            return f"❌ CI setup failed: {e}"

    @tool
    def get_ci_run_logs(repo_name: str, branch: str) -> str:
        """
        Gets logs from the latest CI run for the branch — useful when CI fails.
        Returns: Last 3000 chars from failed job logs.
        Use when get_ci_status says "failure" to understand the cause and fix it.
        """
        try:
            from approval.ci_watcher import get_failure_logs, get_latest_run
            full_repo = allowed_repos.get(repo_name, repo_name)
            run = get_latest_run(full_repo, branch)
            if not run:
                return f"⚠️ No CI runs found for branch `{branch}` yet."
            status     = run.get("status")
            conclusion = run.get("conclusion")
            if status != "completed":
                return f"⏳ CI is still `{status}` on `{branch}` — check back later."
            if conclusion == "success":
                return f"✅ CI passed on `{branch}` — no failures to show."
            logs = get_failure_logs(run["id"], full_repo)
            return f"❌ CI failed on `{branch}`:\n\n{logs}"
        except Exception as e:
            return f"❌ Error fetching CI logs: {e}"

    @tool
    def get_ci_status(repo_name: str, branch: str) -> str:
        """
        Gets the latest GitHub Actions result for the specified branch.
        Useful after creating a PR to track test status.

        Returns: in_progress / success / failure / no_runs with details.
        """
        try:
            import requests as req_lib

            full_repo  = allowed_repos.get(repo_name, repo_name)
            token      = get_gh().requester.auth.token if hasattr(get_gh().requester, "auth") else ""
            # fallback: use env
            import os
            token = token or get_github_token()

            headers = {
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28"
            }

            url = f"https://api.github.com/repos/{full_repo}/actions/runs?branch={branch}&per_page=5"
            resp = req_lib.get(url, headers=headers)

            if resp.status_code != 200:
                return f"❌ GitHub API error {resp.status_code}: {resp.text[:200]}"

            runs = resp.json().get("workflow_runs", [])
            if not runs:
                return f"no_runs: No workflow runs found for branch `{branch}` yet."

            latest = runs[0]
            status     = latest.get("status")      # queued / in_progress / completed
            conclusion = latest.get("conclusion")   # success / failure / cancelled / None
            name       = latest.get("name", "CI")
            run_url    = latest.get("html_url", "")
            created_at = latest.get("created_at", "")

            if status != "completed":
                return f"⏳ {name} is `{status}` on `{branch}`\nStarted: {created_at}\n🔗 {run_url}"

            if conclusion == "success":
                return f"✅ {name} passed on `{branch}`\n🔗 {run_url}"
            elif conclusion == "failure":
                return f"❌ {name} failed on `{branch}`\n🔗 {run_url}"
            else:
                return f"⚠️ {name} ended with `{conclusion}` on `{branch}`\n🔗 {run_url}"

        except Exception as e:
            return f"❌ Error getting CI status: {e}"

    return [
        # Smart search (codebase index)
        search_codebase,
        # Read
        list_repos, list_branches, read_file, read_full_file, read_file_preview,
        read_file_chunk, list_files,
        search_code, get_recent_commits, get_diff,
        get_open_prs, get_file_structure,
        # Write (require approval first)
        create_branch, edit_file, create_file, delete_file,
        create_pr, merge_pr,
        # Approval
        request_approval,
        # Cascade Analysis
        find_usages,
        # CI / GitHub Actions
        check_ci_setup, setup_ci_workflow, get_ci_status, get_ci_run_logs,
    ]
