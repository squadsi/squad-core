"""
v2/agents/executor.py — Write-Enabled Execution Agent

This agent executes approved changes.
It can write files, create branches, and make commits.

Design principles:
1. Only runs AFTER approval — enforced by state machine
2. Follows analysis exactly — no improvisation
3. Creates branch first — never writes to main
4. Atomic operations — all changes or none
5. Clear rollback — can undo if needed
"""

import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, List

from identity.github_token import (
    NoGitHubTokenError,
    get_github_token,
    require_github_token,
)
from workspace.local_repo import ExecutorAuthDegraded

from ..core.state_machine import Task
from .analyzer import AnalysisResult


class ExecutionStatus(str, Enum):
    """Status of execution."""
    SUCCESS = "success"
    PARTIAL = "partial"  # Some changes applied
    FAILED = "failed"
    ROLLBACK = "rollback"  # Changes were rolled back


@dataclass
class FileWriteResult:
    """Result of writing a single file."""
    file_path: str
    success: bool
    error: str = ""
    diff: str = ""


@dataclass
class ExecutionResult:
    """Result of execution."""
    status: ExecutionStatus
    branch_name: str
    files_changed: List[FileWriteResult] = field(default_factory=list)
    commit_sha: str = ""
    pr_url: str = ""
    error: str = ""

    @property
    def is_success(self) -> bool:
        return self.status == ExecutionStatus.SUCCESS

    @property
    def summary(self) -> str:
        """Human-readable summary."""
        if self.status == ExecutionStatus.SUCCESS:
            files = ", ".join(f.file_path for f in self.files_changed if f.success)
            return f"Changed {len(self.files_changed)} files on branch `{self.branch_name}`:\n{files}"
        elif self.status == ExecutionStatus.PARTIAL:
            success_count = sum(1 for f in self.files_changed if f.success)
            return f"Partial execution: {success_count}/{len(self.files_changed)} files changed"
        else:
            return f"Execution failed: {self.error}"


class Executor:
    """
    Write-enabled execution agent.

    Usage:
        executor = Executor(project_id, repos)
        result = await executor.execute(task, analysis_result)

        if result.is_success:
            print(f"Changes on branch: {result.branch_name}")
    """

    # Write tools — controlled and audited
    WRITE_TOOLS = {
        "edit_file",
        "write_file",
        "create_branch",
        "commit_changes",
        "push_changes",
    }

    # Also need read tools for verification
    READ_TOOLS = {
        "read_file",
        "read_full_file",
        "get_diff",
        "search_codebase",
    }

    def __init__(
        self,
        project_id: str,
        project: dict,
        github_token: str = None,
        timeout: int = 300,
        tenant_id: str = "",
    ):
        self.project_id = project_id
        self.project = project
        self.project_name = project.get("name", project_id)
        self.repos = project.get("repos", {})
        # tenant_id is required for GitHub App token resolution. Without
        # it, _get_remote_url can only fall back to the global PAT —
        # which doesn't have access to tenant private repos and produces
        # "Repository not found" 404 (the Example 2026-05-14 failure).
        self.tenant_id = tenant_id or project.get("tenant_id", "") or ""
        if github_token:
            self.github_token = github_token
        elif self.tenant_id and self.repos:
            try:
                self.github_token = require_github_token(self.tenant_id)
            except NoGitHubTokenError:
                # Let the executor surface the error at clone time with
                # the full project + alias context. Storing "" here
                # forces _get_remote_url to retry resolution.
                self.github_token = ""
        else:
            self.github_token = get_github_token() or ""  # noqa: empty-tenant-token
        self.timeout = timeout

    def _generate_branch_name(self, task: Task) -> str:
        """Generate a unique branch name for this execution."""
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        # Sanitize task description for branch name
        desc = re.sub(r'[^a-zA-Z0-9]', '-', task.request[:30]).lower().strip('-')
        return __import__("branding").branch(f"{timestamp}-{desc}")

    def _build_tools(self) -> list:
        """Build tools for execution (read + write)."""
        # V2 enriched tool docstrings (see v2/tools/local_tools.py header).
        from v2.tools.local_tools import build_local_tools

        all_tools = build_local_tools(
            self.project_id,
            self.repos,
            self.github_token,
            self.tenant_id,
        )

        allowed = self.READ_TOOLS | self.WRITE_TOOLS
        return [t for t in all_tools if getattr(t, 'name', '') in allowed]

    def _build_llm(self):
        """
        Build the best available LLM with 3-tier fallback.
        Uses shared api_client for consistent: Primary Key → Bedrock → OAuth.
        """
        from v2.api_client import build_langchain_llm
        return build_langchain_llm("execution")

    def _build_prompt(self, task: Task, analysis: AnalysisResult, branch: str) -> str:
        """Build execution prompt."""
        changes_text = ""
        for change in analysis.changes:
            changes_text += f"""
### File: `{change.file_path}`{f' (line {change.line_number})' if change.line_number else ''}

**Current:**
```
{change.current_code}
```

**Change to:**
```
{change.new_code}
```

**Reason:** {change.reason}

---
"""

        return f"""You are executing approved code changes.

## Task
{task.request}

## Branch
Create and work on branch: `{branch}`

## Changes to Apply
{changes_text}

## Instructions

1. **Create branch** `{branch}` from main
2. **Apply each change exactly as specified** — no modifications
3. **Verify** the changes with `read_file`
4. **Commit** with a clear message
5. **Report** what was changed

## Rules

- **ONLY** apply the changes listed above — nothing extra
- **DO NOT** modify any code not explicitly listed
- **DO NOT** add tests, comments, or "improvements"
- If a change fails, report it and continue with others

## Output Format

After completing:

```
## Changes Applied
- `file1.ext`: [what changed]
- `file2.ext`: [what changed]

## Branch
{branch}

## Commit
[commit SHA]
```
"""

    async def execute(
        self,
        task: Task,
        analysis: AnalysisResult,
    ) -> ExecutionResult:
        """
        Execute approved changes.

        Args:
            task: The approved task
            analysis: Analysis result with changes to apply

        Returns:
            ExecutionResult with branch, files changed, etc.
        """
        import asyncio

        from langgraph.prebuilt import create_react_agent

        if not analysis.needs_changes:
            return ExecutionResult(
                status=ExecutionStatus.SUCCESS,
                branch_name="",
                error="No changes to apply",
            )

        branch = self._generate_branch_name(task)
        tools = self._build_tools()
        llm = self._build_llm()
        prompt = self._build_prompt(task, analysis, branch)

        # Create agent
        agent = create_react_agent(llm, tools)

        try:
            # NOTE: no asyncio.wait_for — executor runs include ratchet / CI
            # fix loops that legitimately take a long time. We never want to
            # kill an in-flight execution and leave the branch half-modified.
            result = await agent.ainvoke({
                "messages": [
                    {"role": "system", "content": prompt},
                    {"role": "user", "content": f"Execute the changes on branch {branch}"},
                ]
            })

            # Parse result — uses TOOL EVIDENCE (not text matching) to
            # detect which files were actually written. Pre-2026-05-18
            # this parsed only the final assistant text with a heuristic
            # `... or "" in output` (always-True), fabricating success
            # for every expected change even when zero tools ran.
            messages = result.get("messages", [])

            # 2026-06-07 incident fix: even when no ExecutorAuthDegraded
            # was raised (e.g. all tool calls were reads that returned
            # the AUTH_ERROR_DO_NOT_PROCEED marker string and the LLM
            # decided to "report failure" instead of attempting a
            # write), check the tool-result messages for the marker.
            # If found, fail the milestone with a classified reason
            # rather than letting `_parse_result` emit a "0 files
            # changed" success that then opens an empty PR.
            for _msg in messages:
                _content = getattr(_msg, "content", "") or ""
                if isinstance(_content, str) and "AUTH_ERROR_DO_NOT_PROCEED" in _content:
                    return ExecutionResult(
                        status=ExecutionStatus.FAILED,
                        branch_name=branch,
                        error=(
                            "auth_degraded: GitHub authentication failed "
                            "for one or more repos during read. Aborted "
                            "before any write to avoid committing code "
                            "based on stale/missing source. Operator: "
                            "verify the Squad GitHub App is installed "
                            "on this project's repos and the agent has "
                            "fresh installation tokens."
                        ),
                    )

            return self._parse_result(messages, branch, analysis)

        except ExecutorAuthDegraded as e:
            # Tool layer raised — classified, customer-friendly failure.
            # See workspace/local_repo.py:ExecutorAuthDegraded docstring
            # for the 2026-06-07 incident context.
            return ExecutionResult(
                status=ExecutionStatus.FAILED,
                branch_name=branch,
                error=(
                    f"auth_degraded: refusing to write to "
                    f"{e.repo_alias!r} — GitHub authentication failed "
                    f"earlier in this milestone "
                    f"({e.prior_failure[:160]}). No PR opened; no "
                    f"half-committed edits. Operator: reinstall the "
                    f"Squad GitHub App on {e.repo_alias} or wait "
                    f"for the installation-token cache to refresh."
                ),
            )

        except Exception as e:
            return ExecutionResult(
                status=ExecutionStatus.FAILED,
                branch_name=branch,
                error=str(e),
            )

    @staticmethod
    def _norm_path(p: str) -> str:
        """Normalize a file path for comparison. Strips leading slash,
        collapses '.' / '..' segments. Cheap; no FS access."""
        try:
            import os.path as _osp
            return _osp.normpath((p or "").lstrip("/").strip()).replace("\\", "/")
        except Exception:
            return (p or "").strip()

    def _parse_result(
        self,
        messages: list,
        branch: str,
        analysis: AnalysisResult,
    ) -> ExecutionResult:
        """Parse execution output into structured result by inspecting
        the ToolMessage trail — NOT the final assistant text.

        For each AIMessage.tool_calls entry whose name is in WRITE_TOOLS,
        look up the corresponding ToolMessage (by tool_call_id) and
        classify its return string as success / error. A file is
        considered successfully changed only when at least one write
        tool returned a non-error result for it. If a later write tool
        on the same file fails, the file is marked failed (caller will
        see PARTIAL status).
        """
        # 1) Collect (file_path, success, error_msg) tuples from tool
        #    evidence. Map tool_call_id → ToolMessage for lookup.
        tool_msgs_by_id: dict[str, Any] = {}
        for m in messages:
            if getattr(m, "type", "") == "tool" or m.__class__.__name__ == "ToolMessage":
                _tid = getattr(m, "tool_call_id", "") or ""
                if _tid:
                    tool_msgs_by_id[_tid] = m

        # Map normalized file_path → list[(success, err_msg)]
        per_file: dict[str, list[tuple[bool, str]]] = {}
        for m in messages:
            # AIMessage has .tool_calls (list of dicts)
            _calls = getattr(m, "tool_calls", None) or []
            if not _calls:
                continue
            for call in _calls:
                name = (call.get("name") if isinstance(call, dict)
                        else getattr(call, "name", "")) or ""
                if name not in self.WRITE_TOOLS:
                    continue
                args = (call.get("args") if isinstance(call, dict)
                        else getattr(call, "args", {})) or {}
                # write_file / edit_file both take `file_path`.
                # create_branch / commit_changes / push_changes don't
                # operate on a specific file — skip path attribution
                # for them; they're tracked separately as commit/push.
                fp = args.get("file_path") or ""
                if not fp:
                    continue
                tid = (call.get("id") if isinstance(call, dict)
                       else getattr(call, "id", "")) or ""
                tmsg = tool_msgs_by_id.get(tid)
                content = ""
                if tmsg is not None:
                    content = str(getattr(tmsg, "content", "") or "")
                lo = content.lower().strip()
                # Tool return convention (v2/tools/local_tools.py):
                #   success → starts with "✅" or contains success markers
                #   failure → starts with "Error" or "Error:" or contains
                #             "error", "not found", "failed"
                is_err = (
                    lo.startswith("error")
                    or lo.startswith("⚠")
                    or " error" in lo[:120]
                    or "not found" in lo[:120]
                    or "failed" in lo[:120]
                )
                norm = self._norm_path(fp)
                per_file.setdefault(norm, []).append(
                    (not is_err, content[:200] if is_err else ""),
                )

        # 2) Reconcile against the expected changes from the analysis.
        files_changed: list[FileWriteResult] = []
        for change in analysis.changes:
            expected = self._norm_path(change.file_path)
            attempts = per_file.get(expected, [])
            if not attempts:
                # No write tool ever targeted this file — real failure.
                # Pre-fix this would have fabricated success.
                files_changed.append(FileWriteResult(
                    file_path=change.file_path,
                    success=False,
                    error="executor never wrote this file (no write tool call observed)",
                ))
                continue
            any_success = any(ok for ok, _ in attempts)
            last_failure = next(
                (err for ok, err in reversed(attempts) if not ok and err),
                "",
            )
            if any_success and not last_failure:
                files_changed.append(FileWriteResult(
                    file_path=change.file_path,
                    success=True,
                ))
            elif any_success and last_failure:
                # Followed-up edit failed → call it failed; the last
                # state of the file on disk isn't guaranteed.
                files_changed.append(FileWriteResult(
                    file_path=change.file_path,
                    success=False,
                    error=last_failure or "last write attempt errored",
                ))
            else:
                files_changed.append(FileWriteResult(
                    file_path=change.file_path,
                    success=False,
                    error=last_failure or "all write attempts errored",
                ))

        # Extract commit SHA from the final assistant text — that's
        # genuinely emitted there per the prompt's "Output Format" block.
        final_text = ""
        for m in reversed(messages):
            if m.__class__.__name__ in ("AIMessage", "AIMessageChunk"):
                final_text = str(getattr(m, "content", "") or "")
                break
        commit_match = re.search(r"[Cc]ommit:?\s*`?([a-f0-9]{7,40})`?", final_text)
        commit_sha = commit_match.group(1) if commit_match else ""

        if not files_changed:
            # No expected changes? Then there's nothing to assert.
            # Empty analysis.changes is handled in execute() earlier
            # (returns SUCCESS with "No changes to apply"); reaching
            # here with no files_changed means the agent ran but the
            # analysis was empty. Treat as failure to be safe.
            return ExecutionResult(
                status=ExecutionStatus.FAILED,
                branch_name=branch,
                error="executor produced no file changes",
            )

        success_count = sum(1 for f in files_changed if f.success)
        total_count = len(files_changed)

        if success_count == total_count:
            status = ExecutionStatus.SUCCESS
        elif success_count > 0:
            status = ExecutionStatus.PARTIAL
        else:
            status = ExecutionStatus.FAILED

        return ExecutionResult(
            status=status,
            branch_name=branch,
            files_changed=files_changed,
            commit_sha=commit_sha,
        )


async def execute_task(
    task: Task,
    project: dict,
    analysis: AnalysisResult,
    tenant_id: str = "",
) -> ExecutionResult:
    """
    Convenience function to execute a task.

    Args:
        task: Approved task to execute
        project: Project dict with repos
        analysis: Analysis result with changes
        tenant_id: For GitHub App token resolution. Falls back to
            project.tenant_id when empty.

    Returns:
        ExecutionResult
    """
    executor = Executor(
        project_id=task.project_id,
        project=project,
        tenant_id=tenant_id or project.get("tenant_id", "") or "",
    )
    return await executor.execute(task, analysis)
