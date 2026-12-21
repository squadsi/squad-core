"""
task_classifier.py — Classify task type and assign adaptive tool budget.

Replaces fixed tool_budget=8 with task-aware budgets.
"""
from dataclasses import dataclass, field
from typing import Literal

TaskType = Literal[
    "pricing_edit",
    "i18n_update",
    "bug_fix",
    "refactor",
    "ci_setup",
    "simple_text",
    "complex_logic",
    "cross_repo",
    "unknown",
]


@dataclass
class TaskProfile:
    task_type: TaskType
    tool_budget: int          # max tool calls for this task type
    recursion_limit: int      # LangGraph recursion limit (tool_budget * ~5)
    requires_preload: bool
    forbidden_assumptions: list = field(default_factory=list)
    required_reads: list = field(default_factory=list)


TASK_PROFILES: dict[str, TaskProfile] = {
    "pricing_edit": TaskProfile(
        task_type="pricing_edit",
        tool_budget=16,
        recursion_limit=80,
        requires_preload=True,
        forbidden_assumptions=[
            "do not derive original/strikethrough price from any discount percentage in the code",
            "do not calculate annual total unless task explicitly states the formula",
            "do not assume any discount applies to prices not mentioned in the task",
            "do not maintain existing discount structures when updating prices",
            "if the task says '$49/month', that value is final — do not backtrack to infer what it used to be",
        ],
        required_reads=["pricing component HTML", "pricing component TS", "i18n files for pricing keys"],
    ),
    "i18n_update": TaskProfile(
        task_type="i18n_update",
        tool_budget=14,
        recursion_limit=70,
        requires_preload=True,
        forbidden_assumptions=[
            "do not change translation keys — only values",
            "do not assume translation applies to all language files unless stated",
        ],
        required_reads=["i18n JSON files", "component using the translation key"],
    ),
    "bug_fix": TaskProfile(
        task_type="bug_fix",
        tool_budget=20,
        recursion_limit=100,
        requires_preload=True,
        forbidden_assumptions=[
            "do not change code unrelated to the reported bug",
            "do not add features while fixing",
        ],
        required_reads=["file with bug", "calling code", "tests if any"],
    ),
    "refactor": TaskProfile(
        task_type="refactor",
        tool_budget=20,
        recursion_limit=100,
        requires_preload=True,
        forbidden_assumptions=[
            "do not change behavior — only structure",
            "do not add new dependencies",
        ],
        required_reads=["all affected files", "tests"],
    ),
    "ci_setup": TaskProfile(
        task_type="ci_setup",
        tool_budget=8,
        recursion_limit=40,
        requires_preload=False,
        forbidden_assumptions=[],
        required_reads=["existing workflows if any", "package.json or equivalent"],
    ),
    "simple_text": TaskProfile(
        task_type="simple_text",
        tool_budget=6,
        recursion_limit=30,
        requires_preload=False,
        forbidden_assumptions=["do not change surrounding code"],
        required_reads=["exact file containing the text"],
    ),
    "complex_logic": TaskProfile(
        task_type="complex_logic",
        tool_budget=20,
        recursion_limit=100,
        requires_preload=True,
        forbidden_assumptions=[],
        required_reads=["all related files", "interfaces/DTOs", "callers"],
    ),
    "cross_repo": TaskProfile(
        task_type="cross_repo",
        tool_budget=30,
        recursion_limit=150,
        requires_preload=True,
        forbidden_assumptions=["do not assume consistency between repos without verifying"],
        required_reads=["relevant files in each repo"],
    ),
    "unknown": TaskProfile(
        task_type="unknown",
        tool_budget=25,
        recursion_limit=120,
        requires_preload=True,
        forbidden_assumptions=[],
        required_reads=[],
    ),
    "url_routing": TaskProfile(
        task_type="complex_logic",
        tool_budget=25,
        recursion_limit=120,
        requires_preload=True,
        forbidden_assumptions=[],
        required_reads=["routing files", "components using routes", "API endpoints"],
    ),
}

# Classification signals
_PRICING_SIGNALS = [
    "price", "pricing", "cost", "discount", "plan", "subscription",
    "$", "monthly", "annually", "tier",
]
_I18N_SIGNALS = [
    "i18n", "translation", "translate", "language", "locale",
    "label", "string key", "text key",
]
_BUG_SIGNALS = [
    "bug", "fix", "error", "broken", "wrong", "crash", "null",
    "exception", "fails", "not working",
]
_REFACTOR_SIGNALS = [
    "refactor", "restructure", "reorganize", "rename class", "extract",
    "move module", "split component",
]
_CI_SIGNALS = [
    "ci", "github actions", "workflow", "pipeline", "test runner",
    "deploy", "build pipeline",
]
_SIMPLE_SIGNALS = [
    "change text", "update text", "typo", "comment", "rename label",
]
_URL_SIGNALS = [
    "url", "route", "routing", "endpoint", "path", "queryparams",
    "routerlink", "navigate", "href",
]


def classify_task(task: str) -> TaskProfile:
    """
    Classify task type and return profile with adaptive tool budget.
    Returns most specific match first.
    """
    t = task.lower()

    if any(s in t for s in _PRICING_SIGNALS):
        return TASK_PROFILES["pricing_edit"]

    if any(s in t for s in _I18N_SIGNALS):
        return TASK_PROFILES["i18n_update"]

    if any(s in t for s in _CI_SIGNALS):
        return TASK_PROFILES["ci_setup"]

    if any(s in t for s in _REFACTOR_SIGNALS):
        return TASK_PROFILES["refactor"]

    if any(s in t for s in _BUG_SIGNALS):
        return TASK_PROFILES["bug_fix"]

    if any(s in t for s in _SIMPLE_SIGNALS):
        return TASK_PROFILES["simple_text"]

    if any(s in t for s in _URL_SIGNALS):
        return TASK_PROFILES["url_routing"]

    # Short tasks are likely simple
    if len(task.split()) <= 10:
        return TASK_PROFILES["simple_text"]

    return TASK_PROFILES["unknown"]
