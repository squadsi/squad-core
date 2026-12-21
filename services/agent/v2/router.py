"""
v2/router.py — LLM-Powered Routing Decisions

Pluggable module that uses LLM (Haiku) for ALL routing decisions.
Each decision has a structured schema — LLM MUST return valid JSON.
Each decision can be individually enabled/disabled via flags.

Decisions:
  1. message_intent     — is this a task, greeting, question, or feedback?
  2. project_routing    — which project, exclude which, switch to which?
  3. expertise_level    — is this user technical or business?
  4. new_task_detection — is this feedback on current task or a completely new task?
  5. reopen_routing     — for reopened tasks, which project should this target?
  6. cross_project      — does this task genuinely need multiple projects?

Cost: ~$0.005 per decision (Haiku, 200-500 tokens)
Total: ~$0.03-0.05 per task for ALL routing decisions
"""

import asyncio
import json
from dataclasses import dataclass
from typing import Optional

# ═══════════════════════════════════════════════════════════════════════
# Feature flags — disable any decision to fall back to cheap heuristic
# ═══════════════════════════════════════════════════════════════════════

ROUTER_FLAGS = {
    "message_intent": True,
    "project_routing": True,
    "expertise_level": True,
    "new_task_detection": True,
    "reopen_routing": True,
    "cross_project": True,
}


def is_enabled(decision: str) -> bool:
    return ROUTER_FLAGS.get(decision, False)


# ═══════════════════════════════════════════════════════════════════════
# Structured response types
# ═══════════════════════════════════════════════════════════════════════

@dataclass
class MessageIntent:
    intent: str       # "task" | "greeting" | "question" | "feedback" | "approval" | "command"
    confidence: float
    greeting_response: str = ""  # If greeting, the response to send
    language: str = "en"         # Detected language of the message


@dataclass
class ProjectRouting:
    action: str           # "use" | "switch_to" | "exclude" | "keep_current"
    project_id: str = ""
    project_name: str = ""
    exclude_ids: list = None
    is_cross_project: bool = False
    reason: str = ""

    def __post_init__(self):
        if self.exclude_ids is None:
            self.exclude_ids = []


@dataclass
class ExpertiseLevel:
    level: str    # "technical" | "business" | "mixed"
    language: str = "en"
    reason: str = ""


@dataclass
class NewTaskDetection:
    is_new_task: bool
    reason: str = ""


@dataclass
class ReopenRouting:
    project_id: str
    project_name: str = ""
    reason: str = ""


@dataclass
class CrossProjectDecision:
    is_cross_project: bool
    target_projects: list = None
    reason: str = ""

    def __post_init__(self):
        if self.target_projects is None:
            self.target_projects = []


# ═══════════════════════════════════════════════════════════════════════
# Core LLM call — shared by all decisions
# ═══════════════════════════════════════════════════════════════════════

async def _ask_router(system: str, user_msg: str, schema_hint: str) -> dict:
    """
    Call Haiku with a structured prompt. Returns parsed JSON dict.
    Falls back to empty dict on any failure.
    """
    try:
        from claude_runner import model_out_limit
        from v2.api_client import get_anthropic_client

        client, model, _ = get_anthropic_client("classification")  # Haiku
        if not client:
            return {}

        prompt = f"{system}\n\nRespond with JSON ONLY. No markdown, no explanation.\nSchema: {schema_hint}"

        # NOTE: no asyncio.wait_for — router LLM calls must complete on
        # their own terms. A slow router is preferable to an aborted request.
        resp = await asyncio.get_event_loop().run_in_executor(
            None,
            lambda: client.messages.create(
                model=model, max_tokens=model_out_limit(model), temperature=0,
                system=prompt,
                messages=[{"role": "user", "content": user_msg}],
            ),
        )
        text = resp.content[0].text.strip()
        # Strip markdown code blocks if present
        if text.startswith("```"):
            text = text.split("```")[1]
            if text.startswith("json"):
                text = text[4:]
            text = text.strip()
        return json.loads(text)
    except Exception as e:
        print(f"[router] LLM call failed: {e}", flush=True)
        return {}


# ═══════════════════════════════════════════════════════════════════════
# Decision 1: Message Intent
# ═══════════════════════════════════════════════════════════════════════

async def classify_message_intent(text: str) -> MessageIntent:
    """Is this a task, greeting, question, or feedback?"""
    if not is_enabled("message_intent"):
        return MessageIntent(intent="task", confidence=0.5)

    data = await _ask_router(
        system=(
            "You classify incoming messages to a software development AI assistant. "
            "Determine the intent of the message."
        ),
        user_msg=text,
        schema_hint='{"intent": "task|greeting|question|feedback|approval|command", "confidence": 0.0-1.0, "greeting_response": "short friendly reply if greeting, empty otherwise", "language": "detected language code (en, ar, etc)"}',
    )

    return MessageIntent(
        intent=data.get("intent", "task"),
        confidence=data.get("confidence", 0.5),
        greeting_response=data.get("greeting_response", ""),
        language=data.get("language", "en"),
    )


# ═══════════════════════════════════════════════════════════════════════
# Decision 2: Project Routing
# ═══════════════════════════════════════════════════════════════════════

async def route_to_project(
    text: str,
    projects: dict,
    current_project_id: str = "",
) -> ProjectRouting:
    """Which project should handle this? Should any be excluded?"""
    if not is_enabled("project_routing"):
        return ProjectRouting(action="keep_current")

    # Build project list for LLM
    proj_list = []
    for pid, p in projects.items():
        proj_list.append(f"- {p.get('name', pid)} (id: {pid}, repos: {list(p.get('repos', {}).keys())})")
    proj_str = "\n".join(proj_list)

    current_name = projects.get(current_project_id, {}).get("name", "unknown") if current_project_id else "none"

    data = await _ask_router(
        system=(
            f"You route messages to the correct software project.\n\n"
            f"Available projects:\n{proj_str}\n\n"
            f"Currently selected: {current_name} ({current_project_id})\n\n"
            f"If the user says to exclude a project, set action='exclude' and list it in exclude_ids.\n"
            f"If the user names a specific project, set action='switch_to'.\n"
            f"If the message doesn't mention projects, set action='keep_current'.\n"
            f"Only set is_cross_project=true if the task GENUINELY needs changes in multiple repos."
        ),
        user_msg=text,
        schema_hint='{"action": "use|switch_to|exclude|keep_current", "project_id": "id or empty", "project_name": "name or empty", "exclude_ids": ["ids to exclude"], "is_cross_project": false, "reason": "one sentence"}',
    )

    return ProjectRouting(
        action=data.get("action", "keep_current"),
        project_id=data.get("project_id", ""),
        project_name=data.get("project_name", ""),
        exclude_ids=data.get("exclude_ids", []),
        is_cross_project=data.get("is_cross_project", False),
        reason=data.get("reason", ""),
    )


# ═══════════════════════════════════════════════════════════════════════
# Decision 3: Expertise Level
# ═══════════════════════════════════════════════════════════════════════

async def detect_expertise(text: str, phone: str = "") -> ExpertiseLevel:
    """Is this user technical or business?"""
    if not is_enabled("expertise_level"):
        return ExpertiseLevel(level="technical")

    data = await _ask_router(
        system=(
            "You determine if a user is technical (developer) or business (non-technical) "
            "based on how they describe their issue.\n\n"
            "Technical signals: mentions file names, function names, error codes, stack traces, "
            "specific endpoints, uses programming terms.\n\n"
            "Business signals: describes symptoms in plain language, mentions user-facing behavior, "
            "uses non-technical descriptions, references business processes."
        ),
        user_msg=text,
        schema_hint='{"level": "technical|business|mixed", "language": "en|ar|etc", "reason": "one sentence"}',
    )

    return ExpertiseLevel(
        level=data.get("level", "technical"),
        language=data.get("language", "en"),
        reason=data.get("reason", ""),
    )


# ═══════════════════════════════════════════════════════════════════════
# Decision 4: New Task Detection
# ═══════════════════════════════════════════════════════════════════════

async def detect_new_task(
    text: str,
    current_task_summary: str = "",
) -> NewTaskDetection:
    """Is this feedback on the current analysis, or a completely new task?"""
    if not is_enabled("new_task_detection"):
        return NewTaskDetection(is_new_task=False)

    data = await _ask_router(
        system=(
            "A user is in the middle of a code analysis session. They sent a new message.\n\n"
            f"Current task being analyzed: {current_task_summary[:300]}\n\n"
            "Determine: is this message FEEDBACK on the current analysis (corrections, "
            "objections, additional context) or a COMPLETELY NEW task (different bug, "
            "different feature, unrelated issue)?"
        ),
        user_msg=text,
        schema_hint='{"is_new_task": true/false, "reason": "one sentence"}',
    )

    return NewTaskDetection(
        is_new_task=data.get("is_new_task", False),
        reason=data.get("reason", ""),
    )


# ═══════════════════════════════════════════════════════════════════════
# Decision 5: Reopen Routing
# ═══════════════════════════════════════════════════════════════════════

async def route_reopen(
    feedback_text: str,
    original_project_id: str,
    original_project_name: str,
    all_projects: dict,
) -> ReopenRouting:
    """For a reopened task, which project should the new analysis target?"""
    if not is_enabled("reopen_routing"):
        return ReopenRouting(project_id=original_project_id, project_name=original_project_name)

    proj_list = "\n".join(
        f"- {p.get('name', pid)} (id: {pid})"
        for pid, p in all_projects.items()
    )

    data = await _ask_router(
        system=(
            f"A task was completed on project '{original_project_name}' ({original_project_id}) "
            f"but the user reopened it with feedback.\n\n"
            f"Available projects:\n{proj_list}\n\n"
            f"Based on the user's feedback, which project should the NEW analysis target?\n"
            f"Default to the original project unless the user EXPLICITLY mentions a different one.\n"
            f"'Fix the backend' with original=v1API → stay on v1API.\n"
            f"'The bug is in Panel not v1API' → switch to Panel."
        ),
        user_msg=feedback_text,
        schema_hint='{"project_id": "target project id", "project_name": "target project name", "reason": "one sentence"}',
    )

    return ReopenRouting(
        project_id=data.get("project_id", original_project_id),
        project_name=data.get("project_name", original_project_name),
        reason=data.get("reason", ""),
    )


# ═══════════════════════════════════════════════════════════════════════
# Decision 6: Cross-Project
# ═══════════════════════════════════════════════════════════════════════

async def decide_cross_project(
    text: str,
    projects: dict,
) -> CrossProjectDecision:
    """Does this task genuinely need changes in multiple repos?"""
    if not is_enabled("cross_project"):
        return CrossProjectDecision(is_cross_project=False)

    proj_list = "\n".join(
        f"- {p.get('name', pid)} (type: {'backend' if any(s in (p.get('name','')+''.join(p.get('repos',{}).keys())).lower() for s in ['api','backend','server']) else 'frontend'})"
        for pid, p in projects.items()
    )

    data = await _ask_router(
        system=(
            f"Determine if this task needs changes in MULTIPLE projects or just one.\n\n"
            f"Available projects:\n{proj_list}\n\n"
            f"Cross-project is RARE. Only true when:\n"
            f"- Task explicitly mentions both frontend AND backend changes\n"
            f"- A URL/route change that affects both routing and API\n"
            f"- A shared data model change that affects both sides\n\n"
            f"NOT cross-project:\n"
            f"- 'fix the backend' → single project\n"
            f"- A backend bug reported via a frontend URL → single project (backend)\n"
            f"- 'the page shows an error' → single project (find which one)"
        ),
        user_msg=text,
        schema_hint='{"is_cross_project": true/false, "target_projects": ["project_ids that need changes"], "reason": "one sentence"}',
    )

    return CrossProjectDecision(
        is_cross_project=data.get("is_cross_project", False),
        target_projects=data.get("target_projects", []),
        reason=data.get("reason", ""),
    )


# ═══════════════════════════════════════════════════════════════════════
# Cost tracking
# ═══════════════════════════════════════════════════════════════════════

_router_call_count = 0
_router_total_calls = 0


def get_router_stats() -> dict:
    return {
        "calls_this_session": _router_call_count,
        "total_calls": _router_total_calls,
        "estimated_cost_usd": _router_total_calls * 0.005,
        "flags": dict(ROUTER_FLAGS),
    }
