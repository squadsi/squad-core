"""
task_researcher.py — Pre-analysis for multi-layer tasks.

Before the agent runs, this module:
1. Parses the task to identify affected layers (frontend/API/backend/DB)
2. Creates a research plan with specific questions to answer
3. Returns a structured pre-analysis that guides the agent

This is the "rational thinking" layer that decomposes tasks properly.
"""

import re
from dataclasses import dataclass
from typing import Literal

Layer = Literal["frontend", "api", "backend", "database", "config", "infra"]


@dataclass
class ResearchQuestion:
    """A specific question the agent must answer before making changes."""
    layer: Layer
    question: str
    search_hints: list[str]  # Suggested search patterns
    required: bool = True


@dataclass
class TaskResearchPlan:
    """Pre-analysis result that guides the agent."""
    task_type: str
    affected_layers: list[Layer]
    questions: list[ResearchQuestion]
    execution_order: list[str]  # Order of operations
    risks: list[str]
    summary: str


# ═══════════════════════════════════════════════════════════════════════════
# URL/Routing Task Analyzer
# ═══════════════════════════════════════════════════════════════════════════

def analyze_url_task(task: str, current_url: str = None) -> TaskResearchPlan:
    """
    Analyzes URL routing changes.

    Example task: "Change URL from /course?id=254 to /course/Insurance_Products_Development"

    This requires:
    1. Frontend: routing config, components using the route
    2. API: service that calls backend with ID vs slug
    3. Backend: endpoint that can resolve course by slug
    4. Database: slug column or title-based lookup
    """

    # Extract URL info
    has_query_params = "?" in (current_url or "") or "id=" in task.lower()
    wants_slug = any(w in task.lower() for w in ["name", "title", "slug", "remove id", "without id"])

    questions = []

    # Frontend questions
    questions.extend([
        ResearchQuestion(
            layer="frontend",
            question="What is the current routing configuration?",
            search_hints=["app-routing", "routes.ts", "router", "path:"],
        ),
        ResearchQuestion(
            layer="frontend",
            question="Which components use this route (links, navigation)?",
            search_hints=["routerLink", "router.navigate", "course?id", "[routerLink]"],
        ),
        ResearchQuestion(
            layer="frontend",
            question="How does the component currently fetch the course data?",
            search_hints=["ActivatedRoute", "queryParams", "params.id", "getCourse"],
        ),
    ])

    # API/Service questions
    questions.extend([
        ResearchQuestion(
            layer="api",
            question="What API endpoint does the frontend call to get course data?",
            search_hints=["getCourse", "course.service", "httpClient", "/api/course"],
        ),
        ResearchQuestion(
            layer="api",
            question="Does the API currently support lookup by slug/title?",
            search_hints=["getBySlug", "getByTitle", "courseTitle", "courseName"],
        ),
    ])

    # Backend questions
    questions.extend([
        ResearchQuestion(
            layer="backend",
            question="What is the current backend endpoint structure?",
            search_hints=["CourseController", "[HttpGet]", "GetCourse", "api/course"],
        ),
        ResearchQuestion(
            layer="backend",
            question="Does the backend have a method to find course by slug/title?",
            search_hints=["FindBySlug", "GetByTitle", "courseTitle", "Where"],
        ),
    ])

    # Database questions
    questions.extend([
        ResearchQuestion(
            layer="database",
            question="Does the Course entity/table have a slug or URL-safe title field?",
            search_hints=["Course.cs", "CourseEntity", "slug", "urlTitle"],
            required=True,
        ),
        ResearchQuestion(
            layer="database",
            question="Is the title field unique and URL-safe?",
            search_hints=["[Index]", "UNIQUE", "title", "constraint"],
        ),
    ])

    return TaskResearchPlan(
        task_type="url_routing_change",
        affected_layers=["frontend", "api", "backend", "database"],
        questions=questions,
        execution_order=[
            "1. Database: Ensure slug/URL-safe title exists (add if needed)",
            "2. Backend: Add/modify endpoint to accept slug parameter",
            "3. API: Update service to call new endpoint with slug",
            "4. Frontend: Update routing config to use path param instead of query",
            "5. Frontend: Update all links/navigation to use new URL format",
            "6. Frontend: Update component to read slug from path param",
        ],
        risks=[
            "SEO: Old URLs will break — need redirects",
            "Caching: CDN/browser caches may serve old routes",
            "Uniqueness: Course titles must be unique for slug routing",
            "Special chars: Title must be URL-safe (encode/sanitize)",
        ],
        summary=(
            "URL structure change requires full-stack coordination:\n"
            "Frontend routing → API service → Backend endpoint → Database slug field"
        ),
    )


# ═══════════════════════════════════════════════════════════════════════════
# Task Type Detection
# ═══════════════════════════════════════════════════════════════════════════

_URL_PATTERNS = [
    r"url", r"route", r"routing", r"path", r"endpoint",
    r"remove.*id", r"without.*id", r"slug", r"query.*param",
]

_CROSS_LAYER_SIGNALS = {
    "url_routing": _URL_PATTERNS,
    "api_change": [r"api", r"endpoint", r"request", r"response"],
    "auth_flow": [r"auth", r"login", r"session", r"token", r"jwt"],
    "data_flow": [r"submit", r"save", r"update.*database", r"persist"],
}


def needs_research(task: str) -> bool:
    """Check if task needs pre-analysis (multi-layer task)."""
    t = task.lower()

    for patterns in _CROSS_LAYER_SIGNALS.values():
        if any(re.search(p, t) for p in patterns):
            return True

    return False


def create_research_plan(task: str, url: str = None) -> TaskResearchPlan | None:
    """
    Creates a research plan for multi-layer tasks.
    Returns None if task is simple (single-layer).
    """
    t = task.lower()

    # URL routing task
    if any(re.search(p, t) for p in _URL_PATTERNS):
        return analyze_url_task(task, url)

    # Add more analyzers here for other task types
    # e.g., analyze_auth_task(), analyze_api_task()

    return None


def format_research_plan_for_agent(plan: TaskResearchPlan) -> str:
    """
    Formats the research plan as instructions for the agent.
    This is injected into the system prompt.
    """
    lines = [
        f"## Pre-Analysis: {plan.task_type}",
        "",
        f"**Affected Layers:** {', '.join(plan.affected_layers)}",
        "",
        "### Research Questions (MUST answer before making changes)",
        "",
    ]

    for i, q in enumerate(plan.questions, 1):
        lines.append(f"{i}. [{q.layer.upper()}] {q.question}")
        lines.append(f"   Search hints: {', '.join(q.search_hints)}")
        lines.append("")

    lines.append("### Execution Order")
    lines.append("")
    for step in plan.execution_order:
        lines.append(f"- {step}")

    lines.append("")
    lines.append("### Risks to Consider")
    for risk in plan.risks:
        lines.append(f"- {risk}")

    lines.append("")
    lines.append("---")
    lines.append(plan.summary)

    return "\n".join(lines)
