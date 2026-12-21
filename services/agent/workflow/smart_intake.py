"""
smart_intake.py — LLM-powered semantic understanding for intake

Replaces regex pattern matching with actual understanding.
Integrates with existing state machine and risk assessment.

Inspired by:
- Superpowers: auto-triggered skills based on context
- Agentic research: gather context before acting
"""

import json
import os
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

from workflow.states import (
    AdmissionStatus,
    RiskLevel,
    SensitiveArea,
    State,
    TaskType,
)


class UserExpertise(str, Enum):
    """Detected user expertise level."""
    DEVELOPER = "developer"           # Uses technical terms, file paths, code
    TECHNICAL_SUPPORT = "tech_support" # Describes symptoms, not causes
    NON_TECHNICAL = "non_technical"   # Business language, vague descriptions
    UNKNOWN = "unknown"


class TaskFlow(str, Enum):
    """Which layer the task starts from."""
    FRONTEND_FIRST = "frontend_first"   # URL, UI, routing, navigation
    BACKEND_FIRST = "backend_first"     # API, database, models
    FULL_STACK = "full_stack"           # Affects both equally
    UNKNOWN = "unknown"


@dataclass
class SmartIntakeResult:
    """Result of smart intake analysis."""
    # Core understanding
    understood_intent: str              # What we think user wants
    confidence: float                   # How confident we are (0-1)

    # Classification
    task_type: TaskType
    sensitive_areas: tuple[SensitiveArea, ...]
    risk_level: RiskLevel

    # Routing
    task_flow: TaskFlow                 # Frontend-first or backend-first
    primary_project: Optional[str]      # Best project for this task
    secondary_projects: list[str]       # Other projects involved

    # User understanding
    user_expertise: UserExpertise

    # Disambiguation
    needs_clarification: bool
    clarification_question: str = ""
    possible_interpretations: list[str] = field(default_factory=list)

    # Auto-research suggestions
    suggested_searches: list[str] = field(default_factory=list)

    # Raw analysis
    reasoning: str = ""


# ═══════════════════════════════════════════════════════════════════════════════
# Intent Detection Prompt
# ═══════════════════════════════════════════════════════════════════════════════

_SMART_INTAKE_PROMPT = """You are analyzing a user message for a coding assistant.

USER MESSAGE:
"{message}"

AVAILABLE PROJECTS:
{projects}

WORKSPACE CONTEXT:
{context}

Analyze this message and respond with EXACTLY this JSON format:
{{
  "understood_intent": "one sentence describing what user actually wants",
  "confidence": 0.0-1.0,
  "task_type": "ui_text_edit|style_change|bug_fix|feature_request|i18n_update|refactor|config_change|ci_change|documentation|analysis_only|url_routing|unknown",
  "sensitive_areas": ["pricing", "auth", "billing", "permissions", "config", "ci", "deployment", "security", "none"],
  "risk_level": "low|medium|high|critical",
  "task_flow": "frontend_first|backend_first|full_stack|unknown",
  "primary_project": "project_id or null",
  "secondary_projects": ["other_project_ids"],
  "user_expertise": "developer|tech_support|non_technical|unknown",
  "needs_clarification": true/false,
  "clarification_question": "question to ask if ambiguous",
  "possible_interpretations": ["interpretation 1", "interpretation 2"],
  "suggested_searches": ["search query 1", "search query 2"],
  "reasoning": "brief explanation of your analysis"
}}

CRITICAL RULES:
1. URL/routing/navigation/links → task_flow = "frontend_first"
2. API/database/models/endpoints → task_flow = "backend_first"
3. If user says "change the price" but context suggests font/display → ASK, don't assume
4. Non-technical users describe SYMPTOMS ("it's broken"), developers describe CAUSES ("null pointer")
5. If you're not 80%+ confident in what user wants → needs_clarification = true
6. NEVER assume technical meaning from non-technical language without clarification

Respond with ONLY the JSON, no other text."""


# ═══════════════════════════════════════════════════════════════════════════════
# Quick Patterns (Fast Path)
# ═══════════════════════════════════════════════════════════════════════════════

_GREETING_PATTERNS = {"hi", "hello", "hey", "thanks", "thank you", "ok", "okay", "yes", "no"}
_CONFIRMATION_PATTERNS = {"y", "n", "✅", "❌"}

def _is_simple_message(text: str) -> Optional[str]:
    """Returns message type if simple, None if needs LLM analysis."""
    t = text.strip().lower()
    if t in _GREETING_PATTERNS:
        return "greeting"
    if t in _CONFIRMATION_PATTERNS:
        return "confirmation"
    if len(t) < 3:
        return "too_short"
    return None


# ═══════════════════════════════════════════════════════════════════════════════
# LLM Integration
# ═══════════════════════════════════════════════════════════════════════════════

def _get_intake_llm():
    """Get LangChain LLM for intake analysis.

    Routes through `stage_model_config` (task_type='metadata') via the
    unified resolver in `v2.api_client.build_langchain_llm`. Provider-
    specific branching here was dropped 2026-05-05 along with the rest
    of the legacy plan logic — every model decision now lives in the DB.
    """
    try:
        from v2.api_client import build_langchain_llm
        return build_langchain_llm("metadata")
    except Exception as e:
        print(f"[smart_intake] LLM init error: {e}")
    return None


def _build_project_context(projects: dict) -> str:
    """Build project description for LLM."""
    if not projects:
        return "(no projects)"

    lines = []
    for pid, p in projects.items():
        name = p.get("name", pid)
        repos = list(p.get("repos", {}).keys())
        desc = p.get("description", "")

        # Infer type from name/repos
        combined = (name + " " + " ".join(repos)).lower()
        if any(w in combined for w in ["frontend", "web", "ui", "angular", "react", "website"]):
            ptype = "frontend"
        elif any(w in combined for w in ["api", "backend", "server", "service"]):
            ptype = "backend"
        elif any(w in combined for w in ["mobile", "flutter", "ios", "android"]):
            ptype = "mobile"
        else:
            ptype = "general"

        lines.append(f"- {pid} ({name}): {ptype} - repos: {repos}")

    return "\n".join(lines)


async def smart_analyze_intake(
    message: str,
    projects: dict,
    workspace_context: str = "",
    user_history: list = None,
) -> SmartIntakeResult:
    """
    Analyze user message with LLM for semantic understanding.

    Args:
        message: User's message
        projects: Available projects {id: {name, repos, ...}}
        workspace_context: CLAUDE.md or workspace description
        user_history: Recent messages for context

    Returns:
        SmartIntakeResult with full analysis
    """
    # Fast path for simple messages
    simple = _is_simple_message(message)
    if simple:
        return SmartIntakeResult(
            understood_intent=f"User sent {simple}",
            confidence=0.95,
            task_type=TaskType.UNKNOWN,
            sensitive_areas=(SensitiveArea.NONE,),
            risk_level=RiskLevel.LOW,
            task_flow=TaskFlow.UNKNOWN,
            primary_project=None,
            secondary_projects=[],
            user_expertise=UserExpertise.UNKNOWN,
            needs_clarification=simple == "too_short",
            clarification_question="Could you provide more details about what you need?" if simple == "too_short" else "",
        )

    llm = _get_intake_llm()
    if not llm:
        # Fallback to basic analysis
        return _fallback_analyze(message, projects)

    # Build prompt
    proj_context = _build_project_context(projects)
    prompt = _SMART_INTAKE_PROMPT.format(
        message=message[:1000],
        projects=proj_context,
        context=workspace_context[:500] if workspace_context else "(none)",
    )

    try:
        response = await llm.ainvoke(prompt)
        result = _parse_llm_response(response.content, projects)
        return result
    except Exception as e:
        print(f"[smart_intake] LLM error: {e}")
        return _fallback_analyze(message, projects)


def _parse_llm_response(content: str, projects: dict) -> SmartIntakeResult:
    """Parse LLM JSON response into SmartIntakeResult."""
    try:
        # Extract JSON from response
        json_match = re.search(r'\{.*\}', content, re.DOTALL)
        if not json_match:
            raise ValueError("No JSON found in response")

        data = json.loads(json_match.group())

        # Map task_type string to enum
        task_type_str = data.get("task_type", "unknown").lower()
        task_type_map = {
            "ui_text_edit": TaskType.UI_TEXT_EDIT,
            "style_change": TaskType.STYLE_CHANGE,
            "bug_fix": TaskType.BUG_FIX,
            "feature_request": TaskType.FEATURE_REQUEST,
            "i18n_update": TaskType.I18N_UPDATE,
            "refactor": TaskType.REFACTOR,
            "config_change": TaskType.CONFIG_CHANGE,
            "ci_change": TaskType.CI_CHANGE,
            "documentation": TaskType.DOCUMENTATION,
            "analysis_only": TaskType.ANALYSIS_ONLY,
            "url_routing": TaskType.FEATURE_REQUEST,  # Map to feature for now
        }
        task_type = task_type_map.get(task_type_str, TaskType.UNKNOWN)

        # Map sensitive areas
        sensitive_areas_raw = data.get("sensitive_areas", ["none"])
        area_map = {
            "pricing": SensitiveArea.PRICING,
            "auth": SensitiveArea.AUTH,
            "billing": SensitiveArea.BILLING,
            "permissions": SensitiveArea.PERMISSIONS,
            "config": SensitiveArea.CONFIG,
            "ci": SensitiveArea.CI,
            "deployment": SensitiveArea.DEPLOYMENT,
            "security": SensitiveArea.SECURITY,
            "none": SensitiveArea.NONE,
        }
        sensitive_areas = tuple(
            area_map.get(a.lower(), SensitiveArea.NONE)
            for a in sensitive_areas_raw
        )
        if not sensitive_areas:
            sensitive_areas = (SensitiveArea.NONE,)

        # Map risk level
        risk_map = {
            "low": RiskLevel.LOW,
            "medium": RiskLevel.MEDIUM,
            "high": RiskLevel.HIGH,
            "critical": RiskLevel.CRITICAL,
        }
        risk_level = risk_map.get(data.get("risk_level", "medium").lower(), RiskLevel.MEDIUM)

        # Map task flow
        flow_map = {
            "frontend_first": TaskFlow.FRONTEND_FIRST,
            "backend_first": TaskFlow.BACKEND_FIRST,
            "full_stack": TaskFlow.FULL_STACK,
        }
        task_flow = flow_map.get(data.get("task_flow", "unknown").lower(), TaskFlow.UNKNOWN)

        # Map user expertise
        expertise_map = {
            "developer": UserExpertise.DEVELOPER,
            "tech_support": UserExpertise.TECHNICAL_SUPPORT,
            "non_technical": UserExpertise.NON_TECHNICAL,
        }
        user_expertise = expertise_map.get(
            data.get("user_expertise", "unknown").lower(),
            UserExpertise.UNKNOWN
        )

        # Validate primary project
        primary_project = data.get("primary_project")
        if primary_project and primary_project not in projects:
            primary_project = None

        # Validate secondary projects
        secondary_projects = [
            p for p in data.get("secondary_projects", [])
            if p in projects and p != primary_project
        ]

        return SmartIntakeResult(
            understood_intent=data.get("understood_intent", ""),
            confidence=float(data.get("confidence", 0.5)),
            task_type=task_type,
            sensitive_areas=sensitive_areas,
            risk_level=risk_level,
            task_flow=task_flow,
            primary_project=primary_project,
            secondary_projects=secondary_projects,
            user_expertise=user_expertise,
            needs_clarification=bool(data.get("needs_clarification", False)),
            clarification_question=data.get("clarification_question", ""),
            possible_interpretations=data.get("possible_interpretations", []),
            suggested_searches=data.get("suggested_searches", []),
            reasoning=data.get("reasoning", ""),
        )

    except Exception as e:
        print(f"[smart_intake] Parse error: {e}")
        return _fallback_analyze("", projects)


def _fallback_analyze(message: str, projects: dict) -> SmartIntakeResult:
    """Basic fallback analysis when LLM fails."""
    msg_lower = message.lower()

    # Basic task type detection
    task_type = TaskType.UNKNOWN
    if any(w in msg_lower for w in ["fix", "bug", "error", "broken"]):
        task_type = TaskType.BUG_FIX
    elif any(w in msg_lower for w in ["add", "create", "new"]):
        task_type = TaskType.FEATURE_REQUEST
    elif any(w in msg_lower for w in ["url", "route", "link", "path"]):
        task_type = TaskType.FEATURE_REQUEST

    # Basic flow detection
    task_flow = TaskFlow.UNKNOWN
    if any(w in msg_lower for w in ["url", "route", "link", "navigation", "page"]):
        task_flow = TaskFlow.FRONTEND_FIRST
    elif any(w in msg_lower for w in ["api", "endpoint", "database", "model"]):
        task_flow = TaskFlow.BACKEND_FIRST

    # Basic project routing
    primary_project = None
    if projects:
        if task_flow == TaskFlow.FRONTEND_FIRST:
            for pid, p in projects.items():
                name = (p.get("name", "") + pid).lower()
                if any(w in name for w in ["frontend", "web", "website", "ui"]):
                    primary_project = pid
                    break
        elif task_flow == TaskFlow.BACKEND_FIRST:
            for pid, p in projects.items():
                name = (p.get("name", "") + pid).lower()
                if any(w in name for w in ["backend", "api", "server"]):
                    primary_project = pid
                    break

        if not primary_project:
            primary_project = list(projects.keys())[0]

    return SmartIntakeResult(
        understood_intent=message[:200],
        confidence=0.5,
        task_type=task_type,
        sensitive_areas=(SensitiveArea.NONE,),
        risk_level=RiskLevel.MEDIUM,
        task_flow=task_flow,
        primary_project=primary_project,
        secondary_projects=[],
        user_expertise=UserExpertise.UNKNOWN,
        needs_clarification=len(message) < 20,
        clarification_question="Could you provide more details?" if len(message) < 20 else "",
    )


# ═══════════════════════════════════════════════════════════════════════════════
# Integration with Existing Intake
# ═══════════════════════════════════════════════════════════════════════════════

def smart_result_to_intake_status(result: SmartIntakeResult) -> AdmissionStatus:
    """Convert SmartIntakeResult to workflow AdmissionStatus."""
    if result.needs_clarification:
        return AdmissionStatus.NEEDS_CLARIFICATION

    if result.confidence >= 0.8:
        return AdmissionStatus.ACCEPTED
    elif result.confidence >= 0.6:
        return AdmissionStatus.ACCEPTED_WITH_UNCERTAINTY
    else:
        return AdmissionStatus.NEEDS_CLARIFICATION


def smart_result_to_state(result: SmartIntakeResult) -> State:
    """Determine next workflow state from SmartIntakeResult."""
    status = smart_result_to_intake_status(result)

    if status == AdmissionStatus.ACCEPTED:
        return State.TASK_REGISTERED
    elif status == AdmissionStatus.ACCEPTED_WITH_UNCERTAINTY:
        return State.AWAITING_SCOPE_CONFIRMATION
    elif status == AdmissionStatus.NEEDS_CLARIFICATION:
        return State.AWAITING_SCOPE_CONFIRMATION
    else:
        return State.BLOCKED


def get_project_order(result: SmartIntakeResult) -> list[str]:
    """Get ordered list of projects based on task flow."""
    projects = []

    if result.primary_project:
        projects.append(result.primary_project)

    projects.extend(result.secondary_projects)

    return projects
