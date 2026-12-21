"""
v2/tools/local_tools.py — V2 fork of agent/tools/local_tools.py with
enriched, model-facing docstrings ported from Claude Code's tool prompts.

Implementation is byte-identical to the V1 shared version
(`agent/tools/local_tools.py`). Only the docstrings — which become the
tool descriptions sent to the model — are richer. Cloned per the
"never modify V1, clone first" rule (memory: feedback_never_touch_v1).

V2 agents (analyzer, discovery, executor, explorer, unified) import from
HERE. V1 (agent/core.py) keeps using agent/tools/local_tools.py untouched.

Docstring guidance ports (with Squad adaptations):
- BashTool/prompt.ts          → run_command
- FileEditTool/prompt.ts      → edit_file
- FileReadTool/prompt.ts      → read_file / read_file_preview / read_full_file
- FileWriteTool/prompt.ts     → write_file
- GrepTool/prompt.ts          → search_codebase
- GlobTool/prompt.ts          → find_files

Dropped CC-only concepts that don't apply: sandbox, PDF, Jupyter, images,
run_in_background, /commit skill, undercover, ant builds, MCP, hooks.
Added Squad-specific reminders: read-only command set, repo parameter,
500-line read cap, line-number prefix gotcha, ripgrep→indexer fallback.
"""

import os
import re
from pathlib import Path
from typing import Optional

from langchain_core.tools import tool

from identity.github_token import get_github_token
from workspace.local_repo import (
    AppTokenUnavailable,
    CloneFailedPermanently,
    ExecutorAuthDegraded,
    PullAuthError,
    get_manager,
)
from workspace.safe_subprocess import safe_run

# Max lines to return in a single read (prevents context overflow)
MAX_LINES = 500
MAX_SEARCH_RESULTS = 30

# ── SDK CLI detection for builder routing ────────────────────────────
#
# The agent container is Python-only (founder rule
# `feedback_preflight_routes_via_builder.md`). When the executor invokes
# an SDK CLI via `run_command` — `dotnet ef migrations add`, `ng build`,
# `pnpm install`, etc — running locally produces "command not found"
# and the LLM falls back to hand-authoring the artifacts (the EF
# migration-without-Designer bug). The builder container has every
# SDK pre-installed and is reachable via `BUILDER_URL`.
#
# When the first token of the command matches one of these CLIs AND
# `BUILDER_URL` is set AND the cwd lives under the shared
# `/workspaces` volume (so the builder sees the same files), we POST
# the command to `{BUILDER_URL}/run` instead of `safe_run`-ing locally.
# A builder failure FAILS the call (W1 security) — no silent local
# execution — unless SQ_BUILDER_LOCAL_FALLBACK=true. With BUILDER_URL unset
# (dev / single-container) commands run locally with the allowlisted env.
_BUILDER_ROUTED_CLIS = frozenset({
    "dotnet",      # all .NET SDK commands including `dotnet ef`
    "ng",          # Angular CLI
    "pnpm",        # pnpm package manager
    "npm",         # npm + npx
    "npx",
    "yarn",        # Yarn classic + berry
    "nx",          # Nx workspace CLI
    "vite",        # Vite project tooling
    "next",        # Next.js CLI
    "vue",         # Vue CLI
    "nuxt",        # Nuxt CLI
    "expo",        # React Native / Expo
    "mvn",         # Maven
    "gradle",      # Gradle
    "./gradlew",   # Gradle wrapper
    "go",          # Go toolchain (build / test / mod)
    "cargo",       # Rust toolchain
    "rake",        # Ruby task runner
    "bundle",      # Bundler
    "rails",       # Rails CLI
    "composer",    # PHP composer
    "artisan",     # Laravel artisan
    "php",         # any `php artisan` etc.
})

_CMD_FIRST_TOKEN_RE = re.compile(r"^\s*([./\w-]+)")


def _first_token(command: str) -> str:
    """Return the first whitespace-delimited token of `command`,
    preserving leading `./` (so `./gradlew` is recognized). Empty
    string when the command is blank/garbage."""
    if not command:
        return ""
    m = _CMD_FIRST_TOKEN_RE.match(command)
    if not m:
        return ""
    tok = m.group(1)
    return tok.lower()



def _clip_out(output: str, limit: int = 10000) -> str:
    """run_command output over the cap: head + tail + outcome lines;
    flag off → the legacy head clip with its '[... truncated ...]' marker."""
    from utils import tool_output as _toc  # noqa: PLC0415
    if not _toc.enabled():
        return output[:limit] + "\n[... truncated ...]"
    return _toc.clip(output, limit, force=True)

def _should_route_to_builder(command: str, cwd: str) -> bool:
    """Decide whether this command must run in the builder container.

    True iff:
      - the first token is an SDK CLI from `_BUILDER_ROUTED_CLIS`, AND
      - `BUILDER_URL` env var is set, AND
      - `cwd` lives under `/workspaces` (the volume both containers
        share), so the builder sees the same files we do.
    """
    if not command:
        return False
    if not os.getenv("BUILDER_URL", "").strip():
        return False
    workspaces_root = os.getenv("WORKSPACES_ROOT", "/workspaces").strip()
    if not cwd or not cwd.startswith(workspaces_root):
        return False
    return _first_token(command) in _BUILDER_ROUTED_CLIS


def _run_via_builder(
    command: str, cwd: str, timeout: Optional[int],
) -> Optional[tuple[int, str, str, bool]]:
    """Run `command` in the builder sandbox (authenticated) and return
    `(returncode, stdout, stderr, timed_out)`.

    W1 security: a sandbox failure (unreachable / 401 / HTTP error) used to
    return None here and the caller silently ran the command LOCALLY in the
    agent container. Now it raises `BuilderUnavailable` (caller turns it into
    a clear tool error) — unless SQ_BUILDER_LOCAL_FALLBACK=true, in which case
    None is returned and the caller runs locally with the allowlisted env.
    Synchronous because `run_command` is a synchronous langchain tool.
    """
    from integrations.builder_client import run_routed
    res = run_routed(command, cwd, int(timeout) if timeout else 600, caller="v2.run_command")
    if res is None:
        return None
    return res.returncode, res.stdout, res.stderr, res.timed_out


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

    # Get or create manager. tenant_id is forwarded so that
    # _resolve_token can self-heal if the token is missing/stale: a
    # manager cached from a prior call without tenant context can be
    # upgraded in place.
    token = github_token or _get_token(tenant_id)
    mgr = get_manager(project_id, repos, token, tenant_id=tenant_id or "")

    # Store metadata for tools that need it
    repo_aliases = list(repos.keys())
    default_repo = repo_aliases[0] if len(repo_aliases) == 1 else None

    # ── Auth-degraded guard (2026-06-07 incident fix) ──────────────────
    # Set is scoped to THIS build_local_tools call (i.e. this milestone's
    # executor run). When a read tool catches PullAuthError /
    # CloneFailedPermanently / AppTokenUnavailable for repo X, we add X
    # here. Every write tool checks this set FIRST and raises
    # ExecutorAuthDegraded if X is in it — the milestone aborts cleanly
    # instead of committing garbage code based on the LLM's prior priors.
    #
    # Why the set is per-call rather than global:
    #   - the L-heavy clone-failure cache (workspace/local_repo.py:66) is
    #     global-per-process and TTL'd at 120s; that's right for the
    #     low-level layer because operator action (PAT rotation, App
    #     reinstall) needs a way to recover within the same process.
    #   - the executor-side guard wants something different: once a
    #     milestone has seen degraded reads, EVERY write in that
    #     milestone must fail, no exceptions. Resetting between
    #     milestones is fine (and is what build_local_tools re-creation
    #     gives us for free).
    #
    # Stores the first error string we saw for each repo so the raised
    # ExecutorAuthDegraded can include "the prior failure was X" for
    # debugging context (and so the customer-facing message is concrete).
    _auth_degraded_repos: dict[str, str] = {}

    def _mark_auth_degraded(repo_name: str, exc: Exception) -> None:
        """Called by read tools when an L-heavy auth exception is caught.
        First failure for a given repo wins (subsequent reads add nothing
        because the repo is already known-degraded)."""
        if repo_name not in _auth_degraded_repos:
            _auth_degraded_repos[repo_name] = (
                f"{type(exc).__name__}: {str(exc)[:300]}"
            )

    def _guard_write(repo_name: str) -> None:
        """Called by every write tool BEFORE attempting the mutation.
        Raises ExecutorAuthDegraded if the repo has been marked degraded
        by a prior failed read. Caller catches at the executor wrapper
        and flips the milestone to failed."""
        prior = _auth_degraded_repos.get(repo_name)
        if prior:
            raise ExecutorAuthDegraded(
                project_id=project_id,
                repo_alias=repo_name,
                prior_failure=prior,
            )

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
        except (PullAuthError, CloneFailedPermanently, AppTokenUnavailable) as e:
            # 2026-06-07 incident fix: classify GitHub auth failures
            # separately so the executor wrapper can flip the milestone
            # to failed instead of letting the LLM treat the error
            # string as a normal read result and write a new file based
            # on its prior conversation context.
            #
            # We DO still return a string here (rather than re-raising)
            # because LangGraph's tool runner expects strings — but the
            # string is now an UNAMBIGUOUS marker that includes the
            # exception type name, and the _auth_degraded_repos set is
            # populated so the NEXT write tool call against this repo
            # raises ExecutorAuthDegraded loudly.
            _mark_auth_degraded(repo_name, e)
            return (
                f"AUTH_ERROR_DO_NOT_PROCEED: {type(e).__name__} for "
                f"repo={repo_name} file={file_path}: {str(e)[:200]}. "
                f"GitHub authentication failed for this repo. The "
                f"executor will abort the milestone on the next write "
                f"attempt — DO NOT write code based on this read. "
                f"DO NOT retry the same read — it will fail again. "
                f"DO NOT proceed to write_file / edit_file."
            )
        except Exception as e:
            return f"Error reading file: {str(e)}"

    @tool
    def read_file(file_path: str, repo: str = "", start_line: int = 0, end_line: int = 0) -> str:
        """Reads a file from the local repo clone.

        Usage:
        - file_path is a path RELATIVE to the repo root (e.g. "src/main.py", NOT "/abs/path").
        - By default, reads up to 500 lines starting from start_line. For larger files, page through with start_line / end_line.
        - When you already know which part of the file you need, only read that part. This matters for large files.
        - Results are returned with `NNNN | content` line-number prefixes. NEVER include the prefix (the digits, the space, or the `|`) in any subsequent edit_file old_text — that's the leading source of "old_text not found" errors.
        - Pass start_line=0 to read from the top; end_line=0 to read to the end (capped at 500 lines).
        - start_line must be <= end_line. start_line past EOF returns an explicit error — read with start_line=0 first if you don't know the file's length.
        - If you read a file that exists but has empty contents, you'll receive an empty result — treat it as truly empty, don't re-read with different ranges.
        - Repos: if the project has multiple repos, you MUST pass `repo`. With one repo, leave it empty.

        Args:
            file_path: Path to file, relative to repo root (e.g. "src/main.py")
            repo: Repo alias (optional if project has only one repo)
            start_line: 1-indexed start line. 0 means "from the beginning".
            end_line: Inclusive end line. 0 means "to end of file" (capped at 500 lines).

        Returns:
            File content with `NNNN | ` line-number prefixes.
        """
        return _read_file_impl(file_path, repo, start_line, end_line)

    @tool
    def read_file_preview(file_path: str, repo: str = "") -> str:
        """Reads the first 500 lines of a file as a quick preview.

        Equivalent to `read_file(file_path, repo, 0, 500)`. Use this when you want
        to orient yourself in a file you've never seen — see imports, exports,
        top-level structure. Follow up with `read_file` ranges to dig deeper into
        specific regions.

        Same line-number-prefix gotcha as read_file: the `NNNN | ` prefix is NOT
        part of the file content; never paste it into edit_file's old_text.

        Args:
            file_path: Path to file, relative to repo root.
            repo: Repo alias (optional if project has only one repo).

        Returns:
            First 500 lines with `NNNN | ` prefixes.
        """
        return _read_file_impl(file_path, repo, 0, MAX_LINES)

    @tool
    def read_full_file(file_path: str, repo: str = "") -> str:
        """Reads a complete file from the local repo clone (capped at 500 lines).

        Use this when you want the WHOLE file at once and you're confident it fits
        in 500 lines. For larger files, prefer `read_file` with explicit start_line /
        end_line ranges so you don't waste budget on irrelevant regions.

        Same line-number-prefix gotcha as read_file: the `NNNN | ` prefix is NOT
        part of the file content; never paste it into edit_file's old_text.

        Args:
            file_path: Path to file, relative to repo root.
            repo: Repo alias (optional if project has only one repo).

        Returns:
            File content with `NNNN | ` prefixes (truncated to 500 lines if longer).
        """
        return _read_file_impl(file_path, repo, 0, 0)

    @tool
    def list_directory(path: str = "", repo: str = "") -> str:
        """Lists the contents of a directory in the repo.

        Usage:
        - Use this to discover files in a directory WITHOUT reading them or grep'ing.
        - For finding files by NAME pattern, use find_files instead.
        - For searching file CONTENT, use search_codebase instead.
        - Returns one entry per line: `📂 name/` for subdirectories, `📄 name (size)` for files.
        - Do NOT use run_command(`ls`) for this — list_directory has structured output and respects the repo boundary.

        Args:
            path: Directory path relative to repo root. Empty string lists the repo root.
            repo: Repo alias (optional if project has only one repo).

        Returns:
            Directory listing.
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
        except (PullAuthError, CloneFailedPermanently, AppTokenUnavailable) as e:
            _mark_auth_degraded(repo_name, e)
            return (
                f"AUTH_ERROR_DO_NOT_PROCEED: {type(e).__name__} for "
                f"repo={repo_name} path={path}: {str(e)[:200]}. "
                f"GitHub auth failed; the executor will abort on the "
                f"next write. DO NOT write code based on this listing."
            )
        except Exception as e:
            return f"Error: {str(e)}"

    @tool
    def search_codebase(
        query: str,
        repo: str = "",
        file_pattern: str = "*",
        output_mode: str = "content",
    ) -> str:
        """A content/regex search tool over the local repo clone.

        Usage:
        - ALWAYS use search_codebase for content searches. NEVER invoke `grep` or `rg`
          via run_command — search_codebase reads the local clone with proper
          permissions and falls back to the project's indexed code DB when the local
          clone is unavailable.
        - `query` supports POSIX ERE regex (e.g. "log.*Error", "foo|bar|baz",
          "function\\s+\\w+"). Underlying engine is `grep -rEn` (extended): alternation
          `a|b|c`, `+`, `?`, `(group)`, and `{n,m}` are all metacharacters — write them
          WITHOUT backslashes. Use `[]` character classes freely. To match a LITERAL
          pipe / paren / brace, escape it (`\\|`, `\\(`, `\\{`).
        - Filter files with `file_pattern` (e.g. "*.ts", "*.py", "**/*.tsx").
        - `output_mode` controls how matches are returned. Pick the cheapest mode
          that answers your question:
            - "content" (default): lines with file:line + match text. Use when you
              need to read the matched code. Capped at 30 matches.
            - "files_with_matches": one file path per line, deduped. Use when you
              only care WHICH files contain the pattern (e.g. "which controllers
              import User"). 10× cheaper for broad imports/usage queries.
            - "count": one line per file as `file:count`. Use to gauge scale
              before deciding strategy (e.g. "how many call sites" — 3 vs 47
              changes the plan).
        - For broad open-ended investigations spanning many search/read rounds, narrow
          first with `find_files` to a relevant subtree, then run search_codebase
          against that subtree's `file_pattern`. Don't hammer one regex across the
          whole repo.

        Args:
            query: Text or regex pattern to search for (POSIX BRE).
            repo: Repo alias (optional if project has only one repo).
            file_pattern: Glob to filter which files are searched (default: all files).
            output_mode: "content" | "files_with_matches" | "count".

        Returns:
            Matching lines (content), one path per line (files_with_matches),
            `file:count` rows (count), or "No matches found".
        """
        repo_name = repo or default_repo
        if not repo_name:
            return f"Error: Multiple repos. Specify repo: {repo_aliases}"

        if repo_name not in repos:
            return f"Error: Unknown repo '{repo_name}'. Available: {repo_aliases}"

        # Validate output_mode early — fail loud, don't silently fall back to
        # "content" (the model would think it got files_with_matches and
        # reason wrongly about the result).
        valid_modes = ("content", "files_with_matches", "count")
        if output_mode not in valid_modes:
            return (
                f"Error: invalid output_mode={output_mode!r}. "
                f"Valid: {', '.join(valid_modes)}."
            )

        try:
            matches = mgr.search_files(repo_name, query, file_pattern)
        except (PullAuthError, CloneFailedPermanently, AppTokenUnavailable) as e:
            # Auth failure during search → mark repo degraded so the
            # next write tool call raises. Don't silently fall back to
            # the code-index path because that returns stale results
            # the LLM can't tell apart from current code.
            _mark_auth_degraded(repo_name, e)
            return (
                f"AUTH_ERROR_DO_NOT_PROCEED: {type(e).__name__} for "
                f"repo={repo_name} query={query!r}: {str(e)[:200]}. "
                f"GitHub auth failed; the executor will abort on the "
                f"next write. DO NOT write code based on cached results."
            )
        except Exception:
            matches = []

        # Fallback: search code_index database if local clone not available.
        # The index returns the same shape ({file, line, content}) so the
        # output_mode reducer below works identically.
        from_index = False
        if not matches:
            try:
                from indexer.search import search_indexed_code
                from workspace.search_pattern import index_search  # noqa: PLC0415 — literals of a|b|(?i)x
                db_matches = index_search(search_indexed_code, project_id, repo_name, query, MAX_SEARCH_RESULTS)
                if db_matches:
                    matches = db_matches
                    from_index = True
            except Exception:
                pass

        if not matches:
            return f"No matches found for: {query}"

        suffix = " (from index)" if from_index else ""

        if output_mode == "files_with_matches":
            # Dedupe while preserving discovery order so the most-recently-
            # matched file (typically the deepest path the engine walked
            # into) doesn't drop to the bottom on a stable dedupe.
            seen: set[str] = set()
            files: list[str] = []
            for m in matches:
                f = m.get("file", "")
                if f and f not in seen:
                    seen.add(f)
                    files.append(f)
            header = f"Files matching '{query}'{suffix}: {len(files)}"
            return header + "\n" + "\n".join(files)

        if output_mode == "count":
            counts: dict[str, int] = {}
            for m in matches:
                f = m.get("file", "")
                if f:
                    counts[f] = counts.get(f, 0) + 1
            ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
            header = (
                f"Match counts for '{query}'{suffix}: "
                f"{sum(counts.values())} matches across {len(counts)} files"
            )
            body = "\n".join(f"{f}:{c}" for f, c in ordered)
            return header + "\n" + body

        # output_mode == "content" — original behavior, preserved verbatim
        # so callers that don't pass output_mode see no change in shape.
        lines = [f"🔍 Found {len(matches)} matches for '{query}'{suffix}:\n"]
        for m in matches[:MAX_SEARCH_RESULTS]:
            lines.append(f"📄 {m['file']}:{m.get('line', '?')}")
            lines.append(f"   {m['content']}")
            lines.append("")

        if len(matches) > MAX_SEARCH_RESULTS:
            lines.append(f"[...and {len(matches) - MAX_SEARCH_RESULTS} more matches]")

        return "\n".join(lines)

    @tool
    def find_files(pattern: str, repo: str = "") -> str:
        """Fast file-name pattern matching across the repo.

        Usage:
        - Use this when you need to find files by NAME. To search file CONTENT,
          use search_codebase instead.
        - `pattern` is a substring match (wrapped in `*pattern*` internally) — pass
          a substring or extension fragment like "*.component.ts", "controller",
          ".env".
        - Returns up to 50 matching paths. If there are more, the count is reported.
        - For open-ended searches that need many rounds (find files, read them,
          search inside, find more), prefer narrowing with one find_files call
          followed by targeted search_codebase calls.
        - Do NOT use run_command(`find ...`) — find_files runs through the
          deadlock-watchdog'd safe_run wrapper and skips `.git`.

        When using `find -regex` or other regex tools elsewhere with alternation,
        put the LONGEST alternative first. Example: `'.*\\.(tsx|ts)'` not
        `'.*\\.(ts|tsx)'` — many regex engines (Oniguruma, leftmost-first) will
        silently skip `.tsx` matches when a shorter prefix matches first.

        Args:
            pattern: File name pattern / substring (e.g. "*.component.ts", "controller").
            repo: Repo alias (optional if project has only one repo).

        Returns:
            List of matching file paths (up to 50).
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

        except (PullAuthError, CloneFailedPermanently, AppTokenUnavailable) as e:
            _mark_auth_degraded(repo_name, e)
            return (
                f"AUTH_ERROR_DO_NOT_PROCEED: {type(e).__name__} for "
                f"repo={repo_name} pattern={pattern!r}: {str(e)[:200]}. "
                f"GitHub auth failed; the executor will abort on the "
                f"next write. DO NOT write code based on this listing."
            )
        except Exception as e:
            return f"Error: {str(e)}"

    # ═══════════════════════════════════════════════════════════════════
    # File Writing Tools
    # ═══════════════════════════════════════════════════════════════════

    @tool
    def edit_file(file_path: str, old_text: str, new_text: str, repo: str = "") -> str:
        """Performs an exact string replacement in a file.

        Usage:
        - You MUST use read_file (or read_file_preview / read_full_file) at least
          once on this file in this conversation BEFORE editing it. Edits use
          exact string matching, so you need to know the file's current contents.
          Editing without reading produces "old_text not found" errors and burned rounds.
        - When taking text from read tool output, preserve the EXACT indentation
          (tabs/spaces) as it appears AFTER the line-number prefix. The prefix
          format is `NNNN | content`. Everything after `| ` is the actual file
          content. NEVER include any part of the line-number prefix (the digits,
          the space, the `|`) in old_text or new_text.
        - ALWAYS prefer editing existing files in the codebase. NEVER create
          new files unless explicitly required.
        - Only use emojis if the user explicitly requests it. Avoid adding emojis
          to files unless asked.
        - The edit will FAIL if old_text is not unique in the file. Either provide
          a larger string with more surrounding context to make it unique, OR
          split into multiple smaller edits, each in a unique region.
        - Use the SMALLEST old_text that is clearly unique — usually 2-4 adjacent
          lines is enough. Avoid pasting 10+ lines of context when less uniquely
          identifies the target; long old_text increases the chance of whitespace
          mismatches.
        - Do NOT add comments explaining the edit (e.g. `// removed`, `// kept
          for compat`). Make the change clean — those comments rot fast and
          belong in the PR description, not the code.
        - For multiple edits to the same file, prefer SEQUENTIAL edit_file calls
          rather than one giant edit covering many regions.

        Args:
            file_path: Path to the file, relative to repo root.
            old_text: Exact text to find (must match exactly including whitespace).
            new_text: Replacement text.
            repo: Repo alias (optional if project has only one repo).

        Returns:
            Success message or error.
        """
        repo_name = repo or default_repo
        if not repo_name:
            return f"Error: Multiple repos. Specify repo: {repo_aliases}"

        if repo_name not in repos:
            return f"Error: Unknown repo '{repo_name}'. Available: {repo_aliases}"

        # 2026-06-07 fix: refuse to write into a repo whose reads
        # auth-failed in this milestone. Raises ExecutorAuthDegraded
        # which the executor wrapper catches to flip the milestone
        # to 'failed' with a clean classified reason.
        _guard_write(repo_name)

        try:
            mgr.edit_file(repo_name, file_path, old_text, new_text)
            return f"✅ Edited {file_path}"
        except FileNotFoundError:
            return f"Error: File not found: {file_path}"
        except ValueError as e:
            return f"Error: {str(e)}"
        except (PullAuthError, CloneFailedPermanently, AppTokenUnavailable) as e:
            # Auth failed at write time (token went stale between the
            # read and the write). Mark degraded + raise so the
            # milestone aborts cleanly without a half-committed edit.
            _mark_auth_degraded(repo_name, e)
            raise ExecutorAuthDegraded(
                project_id=project_id,
                repo_alias=repo_name,
                prior_failure=f"{type(e).__name__}: {str(e)[:200]}",
            ) from e
        except Exception as e:
            return f"Error editing file: {str(e)}"

    @tool
    def write_file(file_path: str, content: str, repo: str = "") -> str:
        """Writes a file to the local repo clone.

        Usage:
        - This tool will OVERWRITE the existing file if there is one at the
          provided path. ALWAYS read_file first to see what's there before
          overwriting an existing file.
        - Prefer edit_file for modifying existing files — it's safer (only
          replaces the diff) and easier to review. Use write_file ONLY for
          creating brand-new files or doing complete rewrites.
        - NEVER create documentation files (*.md, README) unless the user
          explicitly requested them.
        - Only use emojis if the user explicitly requests it. Avoid adding
          emojis to files unless asked.

        Args:
            file_path: Path to the file, relative to repo root.
            content: Complete file content (full file, not a patch).
            repo: Repo alias (optional if project has only one repo).

        Returns:
            Success message or error.
        """
        repo_name = repo or default_repo
        if not repo_name:
            return f"Error: Multiple repos. Specify repo: {repo_aliases}"

        if repo_name not in repos:
            return f"Error: Unknown repo '{repo_name}'. Available: {repo_aliases}"

        # 2026-06-07 fix: refuse to write to an auth-degraded repo.
        _guard_write(repo_name)

        try:
            mgr.write_file(repo_name, file_path, content)
            return f"✅ Wrote {file_path}"
        except (PullAuthError, CloneFailedPermanently, AppTokenUnavailable) as e:
            _mark_auth_degraded(repo_name, e)
            raise ExecutorAuthDegraded(
                project_id=project_id,
                repo_alias=repo_name,
                prior_failure=f"{type(e).__name__}: {str(e)[:200]}",
            ) from e
        except Exception as e:
            return f"Error writing file: {str(e)}"

    # ═══════════════════════════════════════════════════════════════════
    # Git Operations
    # ═══════════════════════════════════════════════════════════════════

    @tool
    def create_branch(branch_name: str, repo: str = "", base_branch: str = "main") -> str:
        """Creates a new git branch in the repo.

        Use this for branch creation — do NOT call `git checkout -b` via
        run_command (that's blocked anyway). Branch from `main` unless the
        user explicitly asks otherwise.

        Args:
            branch_name: Name for the new branch.
            repo: Repo alias (optional if project has only one repo).
            base_branch: Branch to create from (default: "main").

        Returns:
            Success message or error.
        """
        repo_name = repo or default_repo
        if not repo_name:
            return f"Error: Multiple repos. Specify repo: {repo_aliases}"

        if repo_name not in repos:
            return f"Error: Unknown repo '{repo_name}'. Available: {repo_aliases}"

        # 2026-06-07 fix: refuse to branch in an auth-degraded repo.
        # `create_branch` typically wraps a `git checkout -b` against a
        # fetched ref, so a broken-auth repo here means no real branch
        # base and any later push will explode.
        _guard_write(repo_name)

        try:
            success = mgr.create_branch(repo_name, branch_name, base_branch)
            if success:
                return f"✅ Created branch '{branch_name}' from '{base_branch}'"
            else:
                return "Error: Failed to create branch"
        except (PullAuthError, CloneFailedPermanently, AppTokenUnavailable) as e:
            _mark_auth_degraded(repo_name, e)
            raise ExecutorAuthDegraded(
                project_id=project_id,
                repo_alias=repo_name,
                prior_failure=f"{type(e).__name__}: {str(e)[:200]}",
            ) from e
        except Exception as e:
            return f"Error: {str(e)}"

    @tool
    def commit_changes(message: str, repo: str = "") -> str:
        """Commits all currently-modified files in the repo.

        Use this for commits — do NOT call `git commit` via run_command
        (it's blocked). Stages all current modifications and creates a new commit.

        Commit message guidance:
        - Summarize the nature of the changes: "fix:" for bug fixes, "feat:" for
          new features, "refactor:" for restructuring, "docs:" for docs.
        - Focus on the WHY, not the WHAT — the diff already shows what changed.
        - Keep it concise: 1-2 sentences, ideally under 70 chars for the subject.
        - NEVER commit secrets (.env, credentials.json, *.pem). If you see them
          in the diff, abort and surface to the caller.
        - Do NOT skip hooks (no --no-verify). If a pre-commit hook fails, fix
          the underlying issue and create a NEW commit (don't amend).

        Args:
            message: Commit message.
            repo: Repo alias (optional if project has only one repo).

        Returns:
            "✅ Committed: <sha>" or "No changes to commit" or error.
        """
        repo_name = repo or default_repo
        if not repo_name:
            return f"Error: Multiple repos. Specify repo: {repo_aliases}"

        if repo_name not in repos:
            return f"Error: Unknown repo '{repo_name}'. Available: {repo_aliases}"

        # 2026-06-07 fix: refuse to commit in an auth-degraded repo.
        # `git commit` itself doesn't touch the network, but committing
        # garbage from a partially-read repo is exactly the failure
        # mode (the executor wrote new files based on cached priors).
        _guard_write(repo_name)

        try:
            sha = mgr.commit(repo_name, message)
            if sha:
                return f"✅ Committed: {sha[:8]}"
            else:
                return "No changes to commit"
        except (PullAuthError, CloneFailedPermanently, AppTokenUnavailable) as e:
            _mark_auth_degraded(repo_name, e)
            raise ExecutorAuthDegraded(
                project_id=project_id,
                repo_alias=repo_name,
                prior_failure=f"{type(e).__name__}: {str(e)[:200]}",
            ) from e
        except Exception as e:
            return f"Error: {str(e)}"

    @tool
    def push_changes(repo: str = "", branch: str = "") -> str:
        """Pushes committed changes to GitHub.

        Use this for pushes — do NOT call `git push` via run_command
        (it's blocked). NEVER force-push to main/master. If `branch` is empty,
        the current branch is used.

        Args:
            repo: Repo alias (optional if project has only one repo).
            branch: Branch to push (default: current branch).

        Returns:
            "✅ Pushed to origin/<branch>" or error.
        """
        repo_name = repo or default_repo
        if not repo_name:
            return f"Error: Multiple repos. Specify repo: {repo_aliases}"

        if repo_name not in repos:
            return f"Error: Unknown repo '{repo_name}'. Available: {repo_aliases}"

        # 2026-06-07 fix: refuse to push from an auth-degraded repo.
        # `git push` IS the most critical network operation — pushing
        # garbage commits to GitHub is exactly the failure mode we're
        # preventing.
        _guard_write(repo_name)

        try:
            success = mgr.push(repo_name, branch or None)
            if success:
                branch_name = branch or mgr.get_current_branch(repo_name)
                return f"✅ Pushed to origin/{branch_name}"
            else:
                return "Error: Push failed"
        except (PullAuthError, CloneFailedPermanently, AppTokenUnavailable) as e:
            _mark_auth_degraded(repo_name, e)
            raise ExecutorAuthDegraded(
                project_id=project_id,
                repo_alias=repo_name,
                prior_failure=f"{type(e).__name__}: {str(e)[:200]}",
            ) from e
        except Exception as e:
            return f"Error: {str(e)}"

    @tool
    def get_diff(repo: str = "") -> str:
        """Shows the current uncommitted diff in the repo.

        Useful for reviewing edits before commit_changes, or for inspecting
        what's still un-staged. Output is truncated at 200 lines — for full
        review, commit the changes and inspect the commit instead.

        Args:
            repo: Repo alias (optional if project has only one repo).

        Returns:
            Git diff output, or "No uncommitted changes".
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
        """Executes a shell command in the repo directory and returns its output.

        This tool runs in a READ-ONLY sandbox. The following are blocked:
        - Git mutations: `git commit`, `git push`, `git add`, `git stash`,
          `git reset`, `git checkout -b`, `git merge`, `git rebase`, `git tag`.
          Use commit_changes / push_changes / create_branch instead.
        - Destructive ops: `rm -rf`, `rm -r`, `rmdir`, fork bombs (`:(){}`),
          `dd if=`, `> /dev/`.
        - Credential / config exfiltration: `git remote -v`, `git remote get-url`,
          `cat .git/config`, anything reading `credential`.
        - Network exfiltration: `curl`, `wget`, `nc`, `ncat`.

        READ-ONLY git is allowed: `git status`, `git log`, `git diff`,
        `git show`, `git branch`, `git rev-parse`, etc.

        Avoid using run_command for tasks where a dedicated tool exists — the
        dedicated tool is faster, has structured output, and won't clutter context:
        - Read files: use read_file / read_full_file (NOT cat / head / tail)
        - Edit files: use edit_file (NOT sed / awk / `>` redirects)
        - Write files: use write_file (NOT echo > / cat <<EOF)
        - Find files by name: use find_files (NOT find)
        - Search content: use search_codebase (NOT grep / rg)
        - Communicate with the user: return text directly (NOT echo / printf)

        Instructions:
        - If your command will create directories or files, first run `ls` to
          verify the parent directory exists.
        - Always quote file paths that contain spaces (e.g. cd "path with spaces/file").
        - Avoid `cd`. The working directory is the repo root and persists for the
          session — use absolute paths inside the repo instead.
        - Default timeout is 60s. Pass `timeout` (in seconds) for long-running
          commands like builds. The deadlock watchdog kills processes that hang
          on pipes / network reads with no progress.
        - Multiple commands:
          - Independent and parallelizable → make multiple run_command tool calls
            in a SINGLE message (parallel tool calls).
          - Dependent → chain with `&&` in one call.
          - Use `;` only when sequential and you don't care about earlier failures.
          - Do NOT use newlines to separate commands (newlines are fine inside
            quoted strings).
        - Avoid `sleep`:
          - Don't sleep between commands that can run immediately.
          - Don't retry failing commands in a sleep loop — diagnose the root cause.
          - If polling, prefer the dedicated check command (e.g. `gh run view`)
            over a fixed sleep.
        - When using `find -regex` with alternation, put the LONGEST alternative
          FIRST. Example: `'.*\\.(tsx|ts)'` not `'.*\\.(ts|tsx)'` — Oniguruma
          (which backs many `find` builds) is leftmost-first and silently skips
          `.tsx` matches when a shorter prefix matches first.
        - Bash exit code 1 is NOT always an error: grep / rg / diff / test return
          1 to signal "no match" / "files differ" / "false". The output is
          annotated when exit 1 is non-anomalous.

        Args:
            command: Shell command to run.
            repo: Repo alias (optional if project has only one repo).
            timeout: Timeout in seconds (default 60). Use higher values for builds.

        Returns:
            Command stdout + stderr, truncated at 10000 chars.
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
            cwd_str = str(repo_path)

            # ── Builder routing for SDK CLIs ──────────────────────────
            # Agent container is Python-only. SDK commands (dotnet, ng,
            # pnpm, mvn, ...) must run in the builder container which
            # owns the toolchains. Without this routing the executor
            # gets `dotnet: command not found` from `dotnet ef
            # migrations add` and falls back to hand-writing migrations
            # (the EF-migration-without-Designer bug).
            if _should_route_to_builder(command, cwd_str):
                from integrations.builder_client import BuilderUnavailable, unavailable_message
                try:
                    routed = _run_via_builder(command, cwd_str, timeout)
                except BuilderUnavailable as _bu:
                    return f"Error: {unavailable_message(_bu)}"
                if routed is not None:
                    rc, _stdout, _stderr, _to = routed
                    if _to:
                        return (
                            f"Error: command timed out in the builder "
                            f"sandbox after {timeout or 600}s — likely a "
                            f"hung install / network read. Try a smaller "
                            f"scope or a different approach."
                        )
                    output = (_stdout or "") + (_stderr or "")
                    if len(output) > 10000:   # head + tail + outcome lines
                        output = _clip_out(output)
                    if rc == 1:
                        _first = _first_token(command)
                        _exit1_ok = {
                            "grep": "No matches found", "rg": "No matches found",
                            "find": "Some dirs inaccessible", "diff": "Files differ",
                            "test": "Condition false", "[": "Condition false",
                        }
                        if _first in _exit1_ok:
                            output += f"\n(exit 1: {_exit1_ok[_first]} — not an error)"
                    return output or "(no output)"
                # None ⇒ builder failed AND SQ_BUILDER_LOCAL_FALLBACK=true →
                # run locally (allowlisted env). Logged + metered in run_routed.

            result = safe_run(
                command,
                shell=True,
                cwd=cwd_str,
                deadline_seconds=timeout,
            )

            if result.watchdog_fired:
                return (
                    f"Error: command was killed by the deadlock watchdog "
                    f"(ran past {timeout}s with no progress — likely hung "
                    f"on a pipe or network read). Try a different approach."
                )

            output = result.stdout + result.stderr
            if len(output) > 10000:   # head + tail + outcome lines
                output = _clip_out(output)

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
    1. identity.github_token.get_github_token(tenant_id) — handles
       GitHub App installation token first (auto-refreshed every 50min)
       then falls back to the tenant's stored PAT.
    2. Tenant-specific token stored in DB (per-workspace PAT, legacy).
    3. Global GITHUB_TOKEN env var (operator/eval paths only).
    4. Legacy V1 GitHub App token resolver.

    The previous priority order ran the global PAT BEFORE the App token,
    which silently anonymous-cloned private repos when the global PAT
    was missing or scoped to a different account — the Example
    2026-05-14 failure mode.
    """
    if tenant_id:
        try:
            tok = get_github_token(tenant_id) or ""
            if tok:
                return tok
        except Exception:
            pass
        try:
            import db
            tenant = db.get_tenant(tenant_id)
            if tenant:
                token = tenant.get("github_token", "")
                if token:
                    return token
        except Exception:
            pass

    env_token = get_github_token()  # noqa: empty-tenant-token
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
