"""
v2/agents/analyzer.py — Read-Only Analysis Agent

This agent ONLY reads code and produces analysis.
It cannot write, edit, or execute anything.

Design principles:
1. Read-only tools only — no write operations
2. Structured output — parse analysis into actionable items
3. Budget enforcement — max tool calls to prevent runaway
4. Clear failure modes — explicit errors, not empty results
"""

import os
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import List, Optional

from identity.github_token import (
    NoGitHubTokenError,
    get_github_token,
    require_github_token,
)

from ..core.state_machine import Task
from ..prompts import analysis_prompt, cross_project_analysis_prompt


class AnalysisStatus(str, Enum):
    """Status of analysis."""
    SUCCESS = "success"
    NO_CHANGES_NEEDED = "no_changes_needed"
    FAILED = "failed"
    TIMEOUT = "timeout"


@dataclass
class FileChange:
    """A single file change identified in analysis."""
    file_path: str
    line_number: Optional[int]
    current_code: str
    new_code: str
    reason: str


@dataclass
class AnalysisResult:
    """Structured result of analysis."""
    status: AnalysisStatus
    raw_output: str
    changes: List[FileChange] = field(default_factory=list)
    summary: str = ""
    error: str = ""

    @property
    def needs_changes(self) -> bool:
        return self.status == AnalysisStatus.SUCCESS and len(self.changes) > 0

    @property
    def is_success(self) -> bool:
        return self.status in (AnalysisStatus.SUCCESS, AnalysisStatus.NO_CHANGES_NEEDED)


class Analyzer:
    """
    Read-only analysis agent.

    Usage:
        analyzer = Analyzer(project_id, repos, context)
        result = await analyzer.analyze(task)

        if result.needs_changes:
            for change in result.changes:
                print(f"Change: {change.file_path}")
    """

    # Read-only tools — no write operations
    READ_ONLY_TOOLS = {
        "search_codebase",
        "read_file",
        "read_file_preview",
        "read_full_file",
        "list_directory",
        "find_files",
        "find_usages",
        "get_diff",
        "get_recent_commits",
        "list_repos",
        "list_branches",
        "run_command",  # Safe read-only bash (build, test, grep)
    }

    def __init__(
        self,
        project_id: str,
        project: dict,
        context: str = "",
        tool_budget: int = 25,
        timeout: int = 180,
        tenant_id: str = "",
    ):
        self.project_id = project_id
        self.project = project
        self.project_name = project.get("name", project_id)
        self.repos = project.get("repos", {})
        self.context = context
        self.tool_budget = tool_budget
        self.timeout = timeout
        # tenant_id is required for resolving the GitHub App installation
        # token on private repos. Falling back to the global PAT (as the
        # legacy code did when tenant_id was empty) silently anonymously
        # clones private repos and returns "Repository not found" 404.
        self.tenant_id = tenant_id or project.get("tenant_id", "") or ""

    def _build_tools(self) -> list:
        """Build read-only tools for this project."""
        # Import here to avoid circular deps
        # V2 enriched tool docstrings (see v2/tools/local_tools.py header).
        from v2.tools.local_tools import build_local_tools

        # Tenant-scoped App-installation token. If repos is empty,
        # tool construction doesn't actually need a token; we tolerate
        # NoGitHubTokenError in that case. If repos require clone, the
        # token is mandatory and missing → raise.
        github_token = ""
        if self.tenant_id and self.repos:
            try:
                github_token = require_github_token(self.tenant_id)
            except NoGitHubTokenError:
                # Re-raise with project context so the failure surfaces
                # at the actual analyzer call site, not deep inside a
                # tool.
                raise
        elif self.repos:
            # No tenant_id but repos present — best-effort global token.
            # LocalRepoManager._get_remote_url will raise downstream if
            # the global token can't read the repo (private + no access).
            github_token = get_github_token() or ""  # noqa: empty-tenant-token
        all_tools = build_local_tools(
            self.project_id,
            self.repos,
            github_token,
            self.tenant_id,
        )

        # Filter to read-only only
        read_only = [
            t for t in all_tools
            if getattr(t, 'name', '') in self.READ_ONLY_TOOLS
        ]

        # ── Phase 5: atlas tools ─────────────────────────────────────
        # The analyzer's fastest win is querying the persisted atlas
        # FIRST, before grep/read_file. atlas_endpoint('reports/learners')
        # answers "which file is the handler" in one call instead of
        # 5+ greps. atlas_table('MAS_QUI_Attendance') reaches the
        # CROSS-PROJECT linker output, which is the kind of question
        # that single-project local tools can't answer at all.
        try:
            tenant_id = (self.project or {}).get("tenant_id") or ""
            workspace_id = (self.project or {}).get("workspace_id") or ""
            if tenant_id and workspace_id:
                from atlas import build_atlas_tools
                read_only = list(read_only) + build_atlas_tools(
                    tenant_id, workspace_id,
                )
        except Exception as exc:  # noqa: BLE001
            print(
                f"[analyzer] atlas tools unavailable (non-fatal): {exc}",
                flush=True,
            )

        return read_only

    def _build_prompt(self, task: Task, other_projects: List[str] = None) -> str:
        """Build the analysis prompt with context size caps."""
        repos_str = ", ".join(self.repos.keys())

        # Cap context to avoid filling model's context window
        # ~30K chars ≈ 8K tokens — leaves room for tool calls and response
        MAX_CONTEXT_CHARS = 30000
        _context = self.context
        if len(_context) > MAX_CONTEXT_CHARS:
            _context = _context[:MAX_CONTEXT_CHARS] + "\n\n...[context truncated to fit budget]"
            print(f"[analyzer] Context truncated: {len(self.context)} → {MAX_CONTEXT_CHARS} chars", flush=True)

        if other_projects:
            return cross_project_analysis_prompt(
                project_name=self.project_name,
                repos=repos_str,
                other_projects=", ".join(other_projects),
                context=_context,
                task=task.request,
            )
        else:
            return analysis_prompt(
                project_name=self.project_name,
                repos=repos_str,
                context=_context,
                task=task.request,
                tool_budget=self.tool_budget,
            )

    def _build_llm(self):
        """
        Build the best available LLM with 3-tier fallback.
        Uses shared api_client for consistent: Primary Key → Bedrock → OAuth.
        """
        from v2.api_client import build_langchain_llm
        return build_langchain_llm("analysis")

    def _parse_analysis(self, raw_output: str) -> AnalysisResult:
        """Parse raw analysis output into structured result."""
        output_lower = raw_output.lower()

        # Check for "no changes needed"
        if "no changes needed" in output_lower:
            return AnalysisResult(
                status=AnalysisStatus.NO_CHANGES_NEEDED,
                raw_output=raw_output,
                summary=self._extract_reason(raw_output),
            )

        # Parse file changes
        changes = self._extract_changes(raw_output)

        if not changes and not raw_output.strip():
            return AnalysisResult(
                status=AnalysisStatus.FAILED,
                raw_output=raw_output,
                error="Analysis returned empty result",
            )

        return AnalysisResult(
            status=AnalysisStatus.SUCCESS,
            raw_output=raw_output,
            changes=changes,
            summary=self._extract_summary(raw_output),
        )

    def _extract_changes(self, output: str) -> List[FileChange]:
        """Extract file changes from analysis output."""
        changes = []

        # Pattern: File: `path/file.ext` (line X)
        file_pattern = r"[Ff]ile:\s*`([^`]+)`(?:\s*\(line\s*(\d+)\))?"

        # Split by file sections
        sections = re.split(r"(?=File:\s*`)", output)

        for section in sections:
            file_match = re.search(file_pattern, section)
            if not file_match:
                continue

            file_path = file_match.group(1)
            line_num = int(file_match.group(2)) if file_match.group(2) else None

            # Extract current and new code
            current_match = re.search(
                r"[Cc]urrent:?\s*(?:```[\w]*\n?)?(.*?)(?:```|[Cc]hange to:)",
                section,
                re.DOTALL
            )
            new_match = re.search(
                r"[Cc]hange to:?\s*(?:```[\w]*\n?)?(.*?)(?:```|[Ww]hy:|$)",
                section,
                re.DOTALL
            )
            reason_match = re.search(
                r"[Ww]hy:?\s*(.*?)(?:\n\n|$)",
                section,
                re.DOTALL
            )

            current_code = current_match.group(1).strip() if current_match else ""
            new_code = new_match.group(1).strip() if new_match else ""
            reason = reason_match.group(1).strip() if reason_match else ""

            if file_path and (current_code or new_code):
                changes.append(FileChange(
                    file_path=file_path,
                    line_number=line_num,
                    current_code=current_code,
                    new_code=new_code,
                    reason=reason,
                ))

        return changes

    def _extract_summary(self, output: str) -> str:
        """Extract summary from analysis output."""
        # Look for summary section
        summary_match = re.search(
            r"[Ss]ummary:?\s*(.*?)(?:\n\n|Ready|$)",
            output,
            re.DOTALL
        )
        if summary_match:
            return summary_match.group(1).strip()[:500]

        # Fall back to first paragraph
        lines = output.strip().split('\n\n')
        return lines[0][:500] if lines else ""

    def _extract_reason(self, output: str) -> str:
        """Extract reason for no changes needed."""
        reason_match = re.search(
            r"[Rr]eason:?\s*(.*?)(?:\n\n|$)",
            output,
            re.DOTALL
        )
        if reason_match:
            return reason_match.group(1).strip()[:500]
        return "No changes needed for this project."

    async def _run_with_llm(self, llm, tools, prompt, task, timeout):
        """Run analysis agent with a specific LLM.

        NOTE: `timeout` is intentionally ignored. Analyzer runs must never be
        killed mid-flight — a slow model is preferable to a half-analyzed task
        being abandoned. Recovery agent still cleans up genuinely dead sessions
        after a very long grace period.
        """
        from langgraph.prebuilt import create_react_agent

        agent = create_react_agent(llm, tools)
        result = await agent.ainvoke({
            "messages": [
                {"role": "system", "content": prompt},
                {"role": "user", "content": task.request},
            ]
        })
        messages = result.get("messages", [])
        if messages:
            last_message = messages[-1]
            return getattr(last_message, 'content', str(last_message))
        return ""

    def _build_oauth_llm(self, api_key: str):
        """Build the analyzer's LLM via the unified resolver.

        Routes through `stage_model_config` (task_type='analysis') by
        delegating to `v2.api_client.build_langchain_llm`. The previous
        version had two private branches — a `MODEL_PLAN=kimi`
        short-circuit and a `ChatAnthropic`-with-OAuth-transport fallback
        with hardcoded `ANALYSIS_MODEL` env reads — both of which
        bypassed the DB. The OAuth-token path also never matched any
        real customer key shape (`sk-ant-oat*` tokens haven't been used
        since the 2026-04-26 transport-header rollback in
        `v2/api_client._build_oauth_llm`); collapsing to the unified
        path is the cheaper and correct move.
        """
        from v2.api_client import build_langchain_llm
        return build_langchain_llm("analysis")

    def _build_retry_llm(self):
        """Build LLM for retry on timeout — same quality, shorter timeout."""
        from v2.api_client import build_langchain_llm
        return build_langchain_llm("analysis")  # Same Sonnet — don't downgrade quality

    async def analyze(
        self,
        task: Task,
        other_projects: List[str] = None,
    ) -> AnalysisResult:
        """
        Run analysis on a task. Single attempt — no time-based retry. If the
        LLM call errors we fail the task; if it runs long we let it run.
        """
        tools = self._build_tools()
        prompt = self._build_prompt(task, other_projects)

        try:
            llm = self._build_llm()
            raw_output = await self._run_with_llm(llm, tools, prompt, task, self.timeout)
            return self._parse_analysis(raw_output)

        except Exception as e:
            import traceback
            print(f"[analyzer] EXCEPTION: {e}")
            traceback.print_exc()
            return AnalysisResult(
                status=AnalysisStatus.FAILED,
                raw_output="",
                error=str(e),
            )


async def analyze_task(
    task: Task,
    project: dict,
    context: str = "",
    other_projects: List[str] = None,
    tenant_id: str = "",
) -> AnalysisResult:
    """
    Convenience function to analyze a task.

    Args:
        task: Task to analyze
        project: Project dict with repos
        context: Pre-loaded CLAUDE.md context
        other_projects: For cross-project, names of other projects
        tenant_id: Tenant identifier for GitHub App token resolution.
            Falls back to project.tenant_id when empty.

    Returns:
        AnalysisResult
    """
    analyzer = Analyzer(
        project_id=task.project_id,
        project=project,
        context=context,
        tenant_id=tenant_id or project.get("tenant_id", "") or "",
    )
    return await analyzer.analyze(task, other_projects)
