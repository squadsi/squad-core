"""
v2/orchestration/cross_project.py — Cross-Project Orchestrator

Handles tasks that span multiple projects.
Key principle: NOT ALL PROJECTS NEED CHANGES.

Flow:
    1. Plan — identify which projects are POTENTIALLY affected
    2. Analyze — run analysis on each project INDEPENDENTLY
    3. Filter — discard projects with "NO CHANGES NEEDED"
    4. Approve — request approval only for projects WITH changes
    5. Execute — execute only on projects WITH changes

Design principles:
1. Independent analysis — each project analyzed separately
2. Explicit no-change — "NO CHANGES NEEDED" is a valid result
3. Minimal execution — only touch what needs to be touched
4. Clear parent-child — parent task tracks child tasks
"""

import asyncio
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, List, Optional

from ..agents.analyzer import AnalysisResult, AnalysisStatus, Analyzer
from ..agents.executor import ExecutionResult, ExecutionStatus, Executor
from ..core.approval import ApprovalManager, get_approval_manager
from ..core.state_machine import State, StateMachine, Task, get_state_machine
from .task_orchestrator import NotifyFunc, TaskResult


class ProjectPlanResult(str, Enum):
    """Result of planning for a project."""
    NEEDS_CHANGES = "needs_changes"
    NO_CHANGES = "no_changes"
    SKIPPED = "skipped"  # Not relevant to task
    ERROR = "error"


@dataclass
class ProjectAnalysis:
    """Analysis result for a single project in cross-project task."""
    project_id: str
    project_name: str
    result: ProjectPlanResult
    analysis: Optional[AnalysisResult] = None
    child_task_id: Optional[str] = None
    error: str = ""

    @property
    def needs_execution(self) -> bool:
        return self.result == ProjectPlanResult.NEEDS_CHANGES and self.analysis is not None


@dataclass
class CrossProjectResult:
    """Result of cross-project orchestration."""
    parent_task_id: str
    projects_analyzed: int
    projects_with_changes: int
    projects_no_changes: int
    projects_failed: int
    project_results: List[ProjectAnalysis] = field(default_factory=list)
    status: TaskResult = TaskResult.SUCCESS
    error: str = ""

    @property
    def summary(self) -> str:
        """Human-readable summary."""
        lines = [
            f"Cross-project task {self.parent_task_id}",
            f"  Analyzed: {self.projects_analyzed}",
            f"  With changes: {self.projects_with_changes}",
            f"  No changes: {self.projects_no_changes}",
            f"  Failed: {self.projects_failed}",
        ]
        return "\n".join(lines)


class CrossProjectOrchestrator:
    """
    Orchestrates tasks spanning multiple projects.

    Usage:
        orchestrator = CrossProjectOrchestrator(
            projects=[proj1, proj2, proj3],
            notify=my_notifier,
        )

        result = await orchestrator.run(
            owner="user123",
            request="Change login URL from /login to /auth",
        )

        # Result shows which projects need changes
        for pr in result.project_results:
            if pr.needs_execution:
                print(f"{pr.project_name}: {len(pr.analysis.changes)} changes")
            else:
                print(f"{pr.project_name}: no changes needed")
    """

    def __init__(
        self,
        projects: List[dict],
        notify: NotifyFunc,
        state_machine: StateMachine = None,
        approval_manager: ApprovalManager = None,
        context_loader: Callable[[str, dict], str] = None,
        max_parallel: int = 4,
    ):
        self.projects = projects
        self.notify = notify
        self.sm = state_machine or get_state_machine()
        self.approval = approval_manager or get_approval_manager()
        self.load_context = context_loader or (lambda pid, proj: "")
        self.max_parallel = max_parallel

    async def run(
        self,
        owner: str,
        request: str,
        workspace_id: str = "",
    ) -> CrossProjectResult:
        """
        Run cross-project task.

        1. Creates parent task
        2. Analyzes each project independently
        3. Filters to only projects with changes
        4. Requests approval for projects with changes
        5. Waits for approval (or auto-approves)
        6. Executes only on projects with changes
        """
        # Create parent task
        parent_task = self.sm.create_task(
            owner=owner,
            project_id="cross-project",
            request=request,
            project_name="Cross-Project",
            workspace_id=workspace_id,
            is_cross_project=True,
        )

        await self.notify(
            owner,
            f"Starting cross-project analysis across {len(self.projects)} projects..."
        )

        # Phase 1: Analyze all projects
        project_results = await self._analyze_all_projects(
            parent_task=parent_task,
            request=request,
        )

        # Count results
        with_changes = [p for p in project_results if p.needs_execution]
        no_changes = [p for p in project_results if p.result == ProjectPlanResult.NO_CHANGES]
        failed = [p for p in project_results if p.result == ProjectPlanResult.ERROR]

        # Transition parent to analysis complete
        self.sm.transition(
            parent_task.id,
            State.ANALYSIS_COMPLETE,
            actor="system",
            reason=f"Analyzed {len(project_results)} projects, {len(with_changes)} need changes",
        )

        # If no projects need changes, we're done
        if not with_changes:
            self.sm.transition(
                parent_task.id,
                State.COMPLETED,
                actor="system",
                reason="No changes needed across all projects",
            )

            await self.notify(
                owner,
                f"Analysis complete. No changes needed across {len(self.projects)} projects."
            )

            return CrossProjectResult(
                parent_task_id=parent_task.id,
                projects_analyzed=len(project_results),
                projects_with_changes=0,
                projects_no_changes=len(no_changes),
                projects_failed=len(failed),
                project_results=project_results,
                status=TaskResult.SUCCESS,
            )

        # Notify user about changes needed
        changes_summary = self._format_changes_summary(with_changes)
        await self.notify(
            owner,
            f"*Analysis Complete*\n\n"
            f"Changes needed in {len(with_changes)} of {len(self.projects)} projects:\n\n"
            f"{changes_summary}\n\n"
            f"Reply Y to approve all, or N to cancel."
        )

        # Request approval for parent task
        self.approval.request_approval(parent_task.id, requested_by="system")

        return CrossProjectResult(
            parent_task_id=parent_task.id,
            projects_analyzed=len(project_results),
            projects_with_changes=len(with_changes),
            projects_no_changes=len(no_changes),
            projects_failed=len(failed),
            project_results=project_results,
            status=TaskResult.PENDING_APPROVAL,
        )

    async def _analyze_all_projects(
        self,
        parent_task: Task,
        request: str,
    ) -> List[ProjectAnalysis]:
        """Analyze all projects in parallel (with concurrency limit)."""
        # Transition parent to analyzing
        self.sm.transition(
            parent_task.id,
            State.ANALYZING,
            actor="system",
            reason="Starting cross-project analysis",
        )

        # Build other project names for context
        other_project_names = [p.get("name", p.get("id", "")) for p in self.projects]

        # Create analysis tasks with semaphore for concurrency control
        semaphore = asyncio.Semaphore(self.max_parallel)

        async def analyze_with_limit(project: dict) -> ProjectAnalysis:
            async with semaphore:
                return await self._analyze_project(
                    parent_task=parent_task,
                    project=project,
                    request=request,
                    other_projects=[n for n in other_project_names if n != project.get("name", "")],
                )

        # Run all analyses
        results = await asyncio.gather(
            *[analyze_with_limit(p) for p in self.projects],
            return_exceptions=True,
        )

        # Convert exceptions to error results
        project_results = []
        for i, result in enumerate(results):
            if isinstance(result, Exception):
                project = self.projects[i]
                project_results.append(ProjectAnalysis(
                    project_id=project.get("id", ""),
                    project_name=project.get("name", ""),
                    result=ProjectPlanResult.ERROR,
                    error=str(result),
                ))
            else:
                project_results.append(result)

        return project_results

    async def _analyze_project(
        self,
        parent_task: Task,
        project: dict,
        request: str,
        other_projects: List[str],
    ) -> ProjectAnalysis:
        """Analyze a single project."""
        project_id = project.get("id", "")
        project_name = project.get("name", project_id)

        # Create child task
        child_task = self.sm.create_task(
            owner=parent_task.owner,
            project_id=project_id,
            request=request,
            project_name=project_name,
            workspace_id=parent_task.workspace_id,
            is_cross_project=False,
            parent_task_id=parent_task.id,
        )

        # Transition to analyzing
        self.sm.transition(
            child_task.id,
            State.ANALYZING,
            actor="system",
            reason="Cross-project analysis",
        )

        try:
            # Load context for this project
            context = self.load_context(project_id, project)

            # Run analyzer
            analyzer = Analyzer(
                project_id=project_id,
                project=project,
                context=context,
                tenant_id=project.get("tenant_id", "") or "",
            )

            analysis = await analyzer.analyze(
                task=child_task,
                other_projects=other_projects,
            )

            # Determine result based on analysis
            if analysis.status == AnalysisStatus.NO_CHANGES_NEEDED:
                # Explicitly no changes needed
                self.sm.transition(
                    child_task.id,
                    State.COMPLETED,
                    actor="system",
                    reason="No changes needed for this project",
                )
                return ProjectAnalysis(
                    project_id=project_id,
                    project_name=project_name,
                    result=ProjectPlanResult.NO_CHANGES,
                    analysis=analysis,
                    child_task_id=child_task.id,
                )

            elif analysis.status == AnalysisStatus.FAILED or analysis.status == AnalysisStatus.TIMEOUT:
                self.sm.fail(child_task.id, analysis.error)
                return ProjectAnalysis(
                    project_id=project_id,
                    project_name=project_name,
                    result=ProjectPlanResult.ERROR,
                    error=analysis.error,
                    child_task_id=child_task.id,
                )

            elif analysis.needs_changes:
                # Has actual changes
                self.sm.transition(
                    child_task.id,
                    State.ANALYSIS_COMPLETE,
                    actor="system",
                    reason=f"Found {len(analysis.changes)} changes",
                    metadata={"analysis_result": analysis.raw_output},
                )
                return ProjectAnalysis(
                    project_id=project_id,
                    project_name=project_name,
                    result=ProjectPlanResult.NEEDS_CHANGES,
                    analysis=analysis,
                    child_task_id=child_task.id,
                )

            else:
                # Analysis succeeded but no changes (empty changes list)
                self.sm.transition(
                    child_task.id,
                    State.COMPLETED,
                    actor="system",
                    reason="Analysis found no required changes",
                )
                return ProjectAnalysis(
                    project_id=project_id,
                    project_name=project_name,
                    result=ProjectPlanResult.NO_CHANGES,
                    analysis=analysis,
                    child_task_id=child_task.id,
                )

        except Exception as e:
            self.sm.fail(child_task.id, str(e))
            return ProjectAnalysis(
                project_id=project_id,
                project_name=project_name,
                result=ProjectPlanResult.ERROR,
                error=str(e),
                child_task_id=child_task.id,
            )

    def _format_changes_summary(self, projects: List[ProjectAnalysis]) -> str:
        """Format a summary of changes across projects."""
        lines = []
        for pa in projects:
            if pa.analysis and pa.analysis.changes:
                change_count = len(pa.analysis.changes)
                files = ", ".join(c.file_path for c in pa.analysis.changes[:3])
                if len(pa.analysis.changes) > 3:
                    files += f", +{len(pa.analysis.changes) - 3} more"
                lines.append(f"*{pa.project_name}*: {change_count} changes ({files})")
            else:
                lines.append(f"*{pa.project_name}*: changes identified")
        return "\n".join(lines)

    async def execute_approved(
        self,
        parent_task_id: str,
        approver: str,
    ) -> CrossProjectResult:
        """
        Execute approved cross-project task.

        Only executes on projects that need changes (as determined by analysis).
        """
        parent_task = self.sm.get_task_or_raise(parent_task_id)

        if parent_task.state != State.AWAITING_APPROVAL:
            raise ValueError(f"Task is not awaiting approval: {parent_task.state.value}")

        # Approve parent
        self.approval.approve(parent_task_id, approver=approver, reason="Cross-project approval")

        # Get child tasks that need execution
        child_tasks = self._get_child_tasks_needing_execution(parent_task_id)

        if not child_tasks:
            self.sm.transition(
                parent_task_id,
                State.COMPLETED,
                actor="system",
                reason="No child tasks to execute",
            )
            return CrossProjectResult(
                parent_task_id=parent_task_id,
                projects_analyzed=0,
                projects_with_changes=0,
                projects_no_changes=0,
                projects_failed=0,
                status=TaskResult.SUCCESS,
            )

        await self.notify(
            parent_task.owner,
            f"Executing changes across {len(child_tasks)} projects..."
        )

        # Transition parent to executing
        self.sm.transition(
            parent_task_id,
            State.EXECUTING,
            actor="system",
            reason=f"Executing {len(child_tasks)} child tasks",
        )

        # Execute each child task
        results = []
        for child_task in child_tasks:
            result = await self._execute_child_task(child_task)
            results.append(result)

        # Count results
        success_count = sum(1 for r in results if r.status == ExecutionStatus.SUCCESS)
        failed_count = sum(1 for r in results if r.status == ExecutionStatus.FAILED)

        # Determine parent status
        if failed_count == 0:
            self.sm.transition(
                parent_task_id,
                State.COMPLETED,
                actor="system",
                reason=f"All {success_count} projects executed successfully",
            )
            status = TaskResult.SUCCESS
        elif success_count > 0:
            self.sm.transition(
                parent_task_id,
                State.COMPLETED,
                actor="system",
                reason=f"Partial: {success_count} succeeded, {failed_count} failed",
            )
            status = TaskResult.SUCCESS  # Partial success is still success
        else:
            self.sm.fail(parent_task_id, "All child tasks failed")
            status = TaskResult.FAILED

        return CrossProjectResult(
            parent_task_id=parent_task_id,
            projects_analyzed=len(child_tasks),
            projects_with_changes=success_count,
            projects_no_changes=0,
            projects_failed=failed_count,
            status=status,
        )

    def _get_child_tasks_needing_execution(self, parent_task_id: str) -> List[Task]:
        """Get child tasks that are in ANALYSIS_COMPLETE state."""
        # This would query storage for child tasks
        # For now, return tasks from state machine that match parent
        all_tasks = []
        storage = self.sm._storage
        if hasattr(storage, 'get_by_state'):
            all_tasks = storage.get_by_state(State.ANALYSIS_COMPLETE)
        return [t for t in all_tasks if t.parent_task_id == parent_task_id]

    async def _execute_child_task(self, task: Task) -> ExecutionResult:
        """Execute a single child task."""
        # Find project
        project = None
        for p in self.projects:
            if p.get("id") == task.project_id or p.get("name") == task.project_name:
                project = p
                break

        if not project:
            self.sm.fail(task.id, f"Project not found: {task.project_id}")
            return ExecutionResult(
                status=ExecutionStatus.FAILED,
                branch_name="",
                error=f"Project not found: {task.project_id}",
            )

        # Approve child task
        self.approval.approve(task.id, approver="system", reason="Parent task approved")

        # Transition to executing
        self.sm.transition(
            task.id,
            State.EXECUTING,
            actor="system",
            reason="Cross-project execution",
        )

        try:
            # Get analysis from task metadata
            analysis_raw = task.analysis_result
            if not analysis_raw:
                raise ValueError("No analysis result on task")

            # Parse analysis (we stored it during analysis phase)
            from ..agents.analyzer import Analyzer
            analyzer = Analyzer(
                project_id=task.project_id,
                project=project,
                tenant_id=project.get("tenant_id", "") or "",
            )
            analysis = analyzer._parse_analysis(analysis_raw)

            # Run executor
            executor = Executor(
                project_id=task.project_id,
                project=project,
                tenant_id=project.get("tenant_id", "") or "",
            )
            result = await executor.execute(task, analysis)

            if result.is_success:
                self.sm.transition(
                    task.id,
                    State.COMPLETED,
                    actor="system",
                    reason="Execution completed",
                    metadata={"execution_result": result.summary},
                )
            else:
                self.sm.fail(task.id, result.error)

            return result

        except Exception as e:
            self.sm.fail(task.id, str(e))
            return ExecutionResult(
                status=ExecutionStatus.FAILED,
                branch_name="",
                error=str(e),
            )


async def run_cross_project_task(
    projects: List[dict],
    owner: str,
    request: str,
    notify: NotifyFunc,
    context_loader: Callable[[str, dict], str] = None,
    workspace_id: str = "",
) -> CrossProjectResult:
    """
    Convenience function to run a cross-project task.

    Args:
        projects: List of project dicts with 'id', 'name', 'repos' keys
        owner: User ID/phone
        request: The task request
        notify: Async function to send notifications
        context_loader: Function to load CLAUDE.md context for a project
        workspace_id: Workspace ID

    Returns:
        CrossProjectResult
    """
    orchestrator = CrossProjectOrchestrator(
        projects=projects,
        notify=notify,
        context_loader=context_loader,
    )
    return await orchestrator.run(
        owner=owner,
        request=request,
        workspace_id=workspace_id,
    )
