"""
smart_router.py — Intelligent message routing and understanding

This is the main integration point that:
1. Uses smart_intake for semantic understanding
2. Uses disambiguator to catch dangerous ambiguities
3. Integrates with existing state machine
4. Routes to correct projects with proper ordering

Usage in main.py:
    from workflow.smart_router import smart_route_message
    result = await smart_route_message(phone, text, projects, context)
    if result.needs_clarification:
        return {"reply": result.clarification_message}
    # Continue with result.primary_project, result.task_type, etc.
"""

from dataclasses import dataclass
from typing import Optional

from workflow.disambiguator import (
    AmbiguityType,
    DisambiguationResult,
    check_ambiguity,
    format_clarification_message,
)
from workflow.smart_intake import (
    SmartIntakeResult,
    TaskFlow,
    UserExpertise,
    smart_analyze_intake,
    smart_result_to_state,
)
from workflow.states import (
    RiskLevel,
    SensitiveArea,
    State,
    TaskType,
)


@dataclass
class SmartRouteResult:
    """Complete result of smart message routing."""
    # Core routing
    primary_project: Optional[str]
    secondary_projects: list[str]
    project_order: list[str]          # Ordered by task_flow

    # Understanding
    understood_intent: str
    task_type: TaskType
    task_flow: TaskFlow
    confidence: float

    # Risk & sensitivity
    risk_level: RiskLevel
    sensitive_areas: tuple[SensitiveArea, ...]

    # User
    user_expertise: UserExpertise

    # Flow control
    needs_clarification: bool
    clarification_message: str
    clarification_type: AmbiguityType

    # State machine integration
    next_state: State

    # Raw results
    intake_result: SmartIntakeResult
    disambiguation_result: Optional[DisambiguationResult]


async def smart_route_message(
    phone: str,
    message: str,
    projects: dict,
    workspace_context: str = "",
    user_history: list = None,
    user_role: str = "member",
) -> SmartRouteResult:
    """
    Smart message routing with full understanding.

    This is the main entry point that should be called from main.py
    before any task execution.

    Args:
        phone: User phone number
        message: User's message
        projects: Available projects {id: {name, repos, ...}}
        workspace_context: CLAUDE.md or workspace description
        user_history: Recent conversation history
        user_role: User's role (admin, member, viewer)

    Returns:
        SmartRouteResult with routing decision and clarification if needed
    """
    # Step 1: Smart intake analysis
    intake_result = await smart_analyze_intake(
        message=message,
        projects=projects,
        workspace_context=workspace_context,
        user_history=user_history,
    )

    # Step 2: Check for dangerous ambiguity
    disambiguation_result = None
    needs_clarification = intake_result.needs_clarification
    clarification_message = intake_result.clarification_question
    clarification_type = AmbiguityType.NONE

    if not needs_clarification:
        # Even if intake thinks it's clear, check for high-risk ambiguities
        disambiguation_result = check_ambiguity(
            message=message,
            user_expertise=intake_result.user_expertise.value,
        )

        if disambiguation_result.is_ambiguous:
            needs_clarification = True
            clarification_message = format_clarification_message(disambiguation_result)
            clarification_type = disambiguation_result.ambiguity_type

    # Step 3: Determine project order based on task flow
    project_order = _determine_project_order(intake_result, projects)

    # Step 4: Determine next state
    if needs_clarification:
        next_state = State.AWAITING_SCOPE_CONFIRMATION
    else:
        next_state = smart_result_to_state(intake_result)

    return SmartRouteResult(
        primary_project=intake_result.primary_project,
        secondary_projects=intake_result.secondary_projects,
        project_order=project_order,
        understood_intent=intake_result.understood_intent,
        task_type=intake_result.task_type,
        task_flow=intake_result.task_flow,
        confidence=intake_result.confidence,
        risk_level=intake_result.risk_level,
        sensitive_areas=intake_result.sensitive_areas,
        user_expertise=intake_result.user_expertise,
        needs_clarification=needs_clarification,
        clarification_message=clarification_message,
        clarification_type=clarification_type,
        next_state=next_state,
        intake_result=intake_result,
        disambiguation_result=disambiguation_result,
    )


def _determine_project_order(
    intake_result: SmartIntakeResult,
    projects: dict,
) -> list[str]:
    """
    Determine the correct order of projects based on task flow.

    URL/routing → frontend first, then backend
    API/data → backend first, then frontend
    """
    order = []

    # Get all involved projects
    involved = []
    if intake_result.primary_project:
        involved.append(intake_result.primary_project)
    involved.extend(intake_result.secondary_projects)

    if not involved:
        return list(projects.keys())

    # Categorize projects
    frontend_projects = []
    backend_projects = []
    other_projects = []

    for pid in involved:
        p = projects.get(pid, {})
        name = (p.get("name", "") + pid).lower()
        repos = " ".join(p.get("repos", {}).keys()).lower()
        combined = name + " " + repos

        if any(w in combined for w in ["frontend", "web", "website", "ui", "angular", "react"]):
            frontend_projects.append(pid)
        elif any(w in combined for w in ["backend", "api", "server", "service"]):
            backend_projects.append(pid)
        else:
            other_projects.append(pid)

    # Order based on task flow
    if intake_result.task_flow == TaskFlow.FRONTEND_FIRST:
        order = frontend_projects + backend_projects + other_projects
    elif intake_result.task_flow == TaskFlow.BACKEND_FIRST:
        order = backend_projects + frontend_projects + other_projects
    else:
        # Default: use intake order
        order = involved

    # Ensure primary is first if specified
    if intake_result.primary_project and intake_result.primary_project in order:
        order.remove(intake_result.primary_project)
        order.insert(0, intake_result.primary_project)

    return order


# ═══════════════════════════════════════════════════════════════════════════════
# Sync wrapper for non-async contexts
# ═══════════════════════════════════════════════════════════════════════════════

def smart_route_message_sync(
    phone: str,
    message: str,
    projects: dict,
    workspace_context: str = "",
) -> SmartRouteResult:
    """Synchronous wrapper for smart_route_message."""
    import asyncio
    try:
        loop = asyncio.get_event_loop()
        if loop.is_running():
            # Can't use run_until_complete in running loop
            # Return a basic result
            return _basic_route(message, projects)
        return loop.run_until_complete(
            smart_route_message(phone, message, projects, workspace_context)
        )
    except RuntimeError:
        return asyncio.run(
            smart_route_message(phone, message, projects, workspace_context)
        )


def _basic_route(message: str, projects: dict) -> SmartRouteResult:
    """Basic routing when async isn't available."""
    from workflow.smart_intake import _fallback_analyze

    intake = _fallback_analyze(message, projects)
    disambiguation = check_ambiguity(message)

    return SmartRouteResult(
        primary_project=intake.primary_project,
        secondary_projects=intake.secondary_projects,
        project_order=[intake.primary_project] if intake.primary_project else list(projects.keys())[:1],
        understood_intent=intake.understood_intent,
        task_type=intake.task_type,
        task_flow=intake.task_flow,
        confidence=intake.confidence,
        risk_level=intake.risk_level,
        sensitive_areas=intake.sensitive_areas,
        user_expertise=intake.user_expertise,
        needs_clarification=intake.needs_clarification or disambiguation.is_ambiguous,
        clarification_message=intake.clarification_question or format_clarification_message(disambiguation),
        clarification_type=disambiguation.ambiguity_type,
        next_state=State.AWAITING_SCOPE_CONFIRMATION if intake.needs_clarification else State.TASK_REGISTERED,
        intake_result=intake,
        disambiguation_result=disambiguation,
    )


# ═══════════════════════════════════════════════════════════════════════════════
# Helper for main.py integration
# ═══════════════════════════════════════════════════════════════════════════════

def should_skip_smart_routing(message: str) -> bool:
    """Check if message should skip smart routing (commands, confirmations, etc.)."""
    text = message.strip().lower()

    # Commands
    if text.startswith("/"):
        return True

    # Confirmations
    if text in ("✅", "❌", "y", "n", "yes", "no", "ok", "cancel"):
        return True

    # Digit selections
    if text.isdigit():
        return True

    # Multi-digit selections (e.g., "1,2,3")
    if all(c.isdigit() or c == "," for c in text.replace(" ", "")):
        return True

    return False


def format_understanding_confirmation(result: SmartRouteResult) -> str:
    """Format a message showing what we understood, for user confirmation."""
    lines = [f"📋 *Got it:* {result.understood_intent}"]

    if result.project_order:
        proj_str = " → ".join(f"`{p}`" for p in result.project_order)
        lines.append(f"📁 Projects: {proj_str}")

    if result.task_flow != TaskFlow.UNKNOWN:
        flow_str = "Frontend first" if result.task_flow == TaskFlow.FRONTEND_FIRST else "Backend first"
        lines.append(f"🔄 Flow: {flow_str}")

    if result.risk_level in (RiskLevel.HIGH, RiskLevel.CRITICAL):
        lines.append(f"⚠️ Risk: {result.risk_level.value}")

    lines.append("")
    lines.append("Proceed? ✅ / ❌")

    return "\n".join(lines)
