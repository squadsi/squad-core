"""
problem_classifier.py — Classifies a task into structured problem metadata.

Given a task description (already translated to English), determines:
  - Problem type (calculation_bug, ui_bug, missing_feature, performance, etc.)
  - Domain (what business area — progress_tracking, auth, billing, etc.)
  - Sensitivity (where the fix BELONGS — backend, frontend, database, full_stack)
  - Symptoms (what the user observes)
  - Search keywords (code-level terms to find relevant files)
  - Scope questions (what to ask IF the agent can't figure it out)

Runs ONCE per task. Cost: ~$0.001 (Haiku/Flash).
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field


@dataclass
class ProblemClassification:
    problem_type: str = "unknown"          # calculation_bug, ui_bug, missing_feature, api_error, performance, security, data_integrity
    domain: str = "unknown"                # progress_tracking, auth, billing, enrollment, reporting, content, user_management
    sensitivity: str = "backend"           # backend, frontend, database, full_stack, infrastructure
    symptoms: list[str] = field(default_factory=list)      # what the user observes
    keywords: list[str] = field(default_factory=list)      # code-level search terms
    likely_files: list[str] = field(default_factory=list)   # file patterns to look for
    scope_questions: list[str] = field(default_factory=list) # non-technical questions to ask if stuck
    confidence: float = 0.0
    reasoning: str = ""                    # why the classifier made this decision


# ── Sensitivity rules (hard-coded, never trust LLM for these) ────────

BACKEND_DOMAINS = {
    "calculation", "billing", "payment", "progress", "grade", "score",
    "attendance", "authentication", "authorization", "permission",
    "enrollment", "subscription", "pricing", "discount", "coupon",
    "certificate", "completion", "quota", "limit", "rate",
}

FRONTEND_DOMAINS = {
    "display", "layout", "css", "style", "responsive", "animation",
    "color", "font", "alignment", "spacing", "visibility", "toggle",
    "tooltip", "modal", "dropdown", "menu", "navigation",
}

DATABASE_DOMAINS = {
    "migration", "schema", "index", "query", "slow_query", "deadlock",
    "constraint", "foreign_key", "unique", "null", "data_loss",
}


def _infer_sensitivity(problem_type: str, domain: str, keywords: list[str]) -> str:
    """Hard rule: calculations and sensitive data → ALWAYS backend."""
    domain_lower = domain.lower()
    kw_set = {k.lower() for k in keywords}

    if any(d in domain_lower for d in BACKEND_DOMAINS) or any(d in kw_set for d in BACKEND_DOMAINS):
        return "backend"
    if any(d in domain_lower for d in FRONTEND_DOMAINS) or any(d in kw_set for d in FRONTEND_DOMAINS):
        return "frontend"
    if any(d in domain_lower for d in DATABASE_DOMAINS) or any(d in kw_set for d in DATABASE_DOMAINS):
        return "database"
    if problem_type in ("calculation_bug", "data_integrity", "security"):
        return "backend"
    if problem_type in ("ui_bug", "responsive"):
        return "frontend"
    return "full_stack"


def classify_problem(task_text: str, project_context: str = "") -> ProblemClassification:
    """
    Classify a task into structured problem metadata.

    Args:
        task_text: The task description (in English, already translated)
        project_context: Optional CLAUDE.md content for domain awareness

    Returns:
        ProblemClassification with all fields populated
    """
    # Try LLM classification
    try:
        result = _llm_classify(task_text, project_context)
        if result and result.confidence > 0.3:
            # Override sensitivity with hard rules
            result.sensitivity = _infer_sensitivity(result.problem_type, result.domain, result.keywords)
            return result
    except Exception as e:
        print(f"[problem_classifier] LLM failed: {e}")

    # Fallback: regex-based classification
    return _regex_classify(task_text)


def _llm_classify(task_text: str, project_context: str) -> ProblemClassification | None:
    """Use LLM to classify the problem."""
    from claude_runner import _get_litellm_model, model_out_limit, quick_llm

    context_hint = ""
    if project_context:
        # Extract just the architecture/domain sections (not full CLAUDE.md)
        sections = []
        for section in project_context.split("##"):
            header = section.split("\n")[0].strip().lower()
            if any(k in header for k in ["architecture", "domain", "key file", "endpoint", "chain", "overview"]):
                sections.append("##" + section[:500])
        if sections:
            context_hint = f"\n\nProject context:\n{''.join(sections[:3])}"

    prompt = f"""Classify this software task. Return ONLY valid JSON, no explanation.

Task: {task_text}{context_hint}

Return JSON:
{{
  "problem_type": "calculation_bug|ui_bug|missing_feature|api_error|performance|security|data_integrity|config|refactor",
  "domain": "one or two words describing the business domain (e.g. progress_tracking, user_auth, billing)",
  "symptoms": ["what the user observes", "max 3 items"],
  "keywords": ["code-level search terms", "function names", "variable patterns", "max 10"],
  "likely_files": ["file name patterns to search for", "e.g. progress_service", "attendance_controller"],
  "scope_questions": ["non-technical questions to ask the user if needed", "max 2"],
  "confidence": 0.0-1.0,
  "reasoning": "one sentence explaining your classification"
}}"""

    _pc_model, _ = _get_litellm_model("metadata")
    response = quick_llm(
        messages=[{"role": "user", "content": prompt}],
        task_type="metadata",
        max_tokens=model_out_limit(_pc_model),
    )

    if not response:
        return None

    # Parse JSON
    match = re.search(r'\{.*\}', response, re.DOTALL)
    if not match:
        return None

    try:
        data = json.loads(match.group())
    except json.JSONDecodeError:
        return None

    return ProblemClassification(
        problem_type=data.get("problem_type", "unknown"),
        domain=data.get("domain", "unknown"),
        sensitivity="backend",  # will be overridden
        symptoms=data.get("symptoms", []),
        keywords=data.get("keywords", []),
        likely_files=data.get("likely_files", []),
        scope_questions=data.get("scope_questions", []),
        confidence=float(data.get("confidence", 0.5)),
        reasoning=data.get("reasoning", ""),
    )


def _regex_classify(task_text: str) -> ProblemClassification:
    """Fallback regex-based classification when LLM fails."""
    text_lower = task_text.lower()

    # Problem type
    if any(w in text_lower for w in ["wrong", "incorrect", "miscalcul", "doesn't match", "not correct"]):
        ptype = "calculation_bug"
    elif any(w in text_lower for w in ["not showing", "hidden", "invisible", "can't see", "layout", "broken ui"]):
        ptype = "ui_bug"
    elif any(w in text_lower for w in ["add", "create", "implement", "new feature", "missing"]):
        ptype = "missing_feature"
    elif any(w in text_lower for w in ["slow", "timeout", "hang", "lag", "performance"]):
        ptype = "performance"
    elif any(w in text_lower for w in ["error", "500", "crash", "exception", "fail"]):
        ptype = "api_error"
    else:
        ptype = "unknown"

    # Domain
    domain = "unknown"
    domain_map = {
        "progress_tracking": ["progress", "attendance", "watch", "completion", "percentage"],
        "auth": ["login", "password", "auth", "token", "session", "permission"],
        "billing": ["payment", "price", "billing", "subscription", "invoice", "charge"],
        "enrollment": ["enroll", "register", "signup", "course", "join"],
        "content": ["video", "lesson", "module", "content", "media", "upload"],
        "reporting": ["report", "analytics", "statistics", "dashboard", "chart"],
        "user_management": ["user", "profile", "account", "role", "settings"],
    }
    for d, words in domain_map.items():
        if any(w in text_lower for w in words):
            domain = d
            break

    # Keywords
    keywords = re.findall(r'[a-zA-Z_]{4,}', text_lower)
    keywords = list(dict.fromkeys(keywords))[:10]

    sensitivity = _infer_sensitivity(ptype, domain, keywords)

    return ProblemClassification(
        problem_type=ptype,
        domain=domain,
        sensitivity=sensitivity,
        symptoms=[task_text[:100]],
        keywords=keywords,
        likely_files=[],
        scope_questions=["Does this happen with all items or a specific one?"],
        confidence=0.4,
        reasoning="Regex-based fallback classification",
    )
