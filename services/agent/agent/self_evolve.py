"""
self_evolve.py — Self-Evolving Agent System

Inspired by: Hive, EvoAgentX, Agentic Context Engine

Core concept: Agents that learn from every failure and success.
No more "send Y to retry" — the agent automatically:
1. Diagnoses why it failed
2. Generates a fix for its approach
3. Retries with improved strategy
4. Stores learnings for future tasks
"""

import hashlib
import json
import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable, Optional

from observability.log_privacy import text_tag

# Simple logging setup
log = logging.getLogger("self_evolve")


@dataclass
class FailureContext:
    """Complete context of a failure for diagnosis."""
    task: str
    error_type: str
    error_message: str
    tools_used: list[str] = field(default_factory=list)
    tool_results: list[dict] = field(default_factory=list)
    analysis_text: str = ""
    time_spent_ms: int = 0
    iteration: int = 1
    project_id: str = ""

    @property
    def signature(self) -> str:
        key = f"{self.error_type}:{self.task[:100]}"
        return hashlib.md5(key.encode()).hexdigest()[:12]


@dataclass
class Diagnosis:
    """Diagnosis of what went wrong."""
    root_cause: str
    category: str
    confidence: float
    suggested_fixes: list[str]
    should_retry: bool
    retry_strategy: str = ""


@dataclass
class PromptImprovement:
    """Improvement to apply to the prompt."""
    type: str
    content: str
    target: str = ""
    reason: str = ""


@dataclass
class Learning:
    """A learning to store for future use."""
    task_pattern: str
    failure_type: str
    solution: str
    success_rate: float = 0.0
    usage_count: int = 0
    created_at: float = field(default_factory=time.time)
    last_used: float = field(default_factory=time.time)


class FailureDiagnoser:
    """Diagnoses why an agent failed and suggests fixes."""

    FAILURE_PATTERNS = {
        "timeout": {
            "indicators": ["timed out", "timeout", "exceeded", "too long"],
            "category": "timeout",
            "fixes": [
                "Reduce search scope — be more specific",
                "Use read_file_preview instead of read_full_file",
                "Limit to 3 most relevant files",
            ],
            "retry_strategy": "reduce_scope",
        },
        "rate_limit": {
            "indicators": ["rate limit", "429", "too many requests", "quota"],
            "category": "api_error",
            "fixes": [
                "Wait 30 seconds before retry",
                "Use cached results if available",
            ],
            "retry_strategy": "wait_and_retry",
        },
        "no_results": {
            "indicators": ["no matches", "not found", "empty", "no results"],
            "category": "no_results",
            "fixes": [
                "Try broader search terms",
                "Search for partial matches",
            ],
            "retry_strategy": "broaden_search",
        },
        "auth_error": {
            "indicators": ["401", "403", "unauthorized", "forbidden"],
            "category": "api_error",
            "fixes": [
                "Use local file operations instead",
            ],
            "retry_strategy": "use_local",
        },
        "recursion": {
            "indicators": ["recursion", "max iterations", "too many steps"],
            "category": "scope_too_large",
            "fixes": [
                "Break task into smaller subtasks",
                "Focus on single file at a time",
            ],
            "retry_strategy": "decompose",
        },
    }

    @classmethod
    def diagnose(cls, context: FailureContext) -> Diagnosis:
        error_lower = context.error_message.lower()

        for pattern_name, pattern in cls.FAILURE_PATTERNS.items():
            if any(ind in error_lower for ind in pattern["indicators"]):
                return Diagnosis(
                    root_cause=f"Detected pattern: {pattern_name}",
                    category=pattern["category"],
                    confidence=0.85,
                    suggested_fixes=pattern["fixes"],
                    should_retry=True,
                    retry_strategy=pattern["retry_strategy"],
                )

        return Diagnosis(
            root_cause=f"Unknown failure: {context.error_type}",
            category="unknown",
            confidence=0.5,
            suggested_fixes=["Retry with simpler approach"],
            should_retry=context.iteration < 3,
            retry_strategy="simplify",
        )


class PromptImprover:
    """Generates improvements to prompts based on diagnosis."""

    STRATEGIES = {
        "reduce_scope": """
SCOPE REDUCTION (auto-applied):
- Focus on MAX 3 most relevant files
- Use read_file_preview (not full file)
- Stop after 8 tool calls
""",
        "broaden_search": """
SEARCH STRATEGY (auto-applied):
- Try partial/fuzzy matches
- Check common locations: src/, lib/, app/
""",
        "use_local": """
LOCAL-ONLY MODE (auto-applied):
- Use ONLY local tools: read_file, search_codebase
- Do NOT use GitHub API tools
""",
        "decompose": """
TASK DECOMPOSITION (auto-applied):
- Break into subtasks of MAX 3 files each
- Complete one subtask fully before next
""",
        "simplify": """
SIMPLIFIED APPROACH (auto-applied):
- Focus on the SINGLE most important change
- Produce minimal working solution first
""",
        "wait_and_retry": """
RATE LIMIT RECOVERY:
- Using cached/local data where possible
- Minimizing API calls
""",
    }

    @classmethod
    def generate_improvement(cls, diagnosis: Diagnosis, context: FailureContext) -> PromptImprovement:
        content = cls.STRATEGIES.get(diagnosis.retry_strategy, cls.STRATEGIES["simplify"])
        return PromptImprovement(
            type="prepend",
            content=content,
            reason=f"{diagnosis.root_cause} (iteration {context.iteration})",
        )


class LearningStore:
    """Persistent storage for agent learnings."""

    def __init__(self, store_path: str = None):
        self.store_path = store_path or os.path.join(
            os.path.dirname(__file__), "..", "data", "learnings.json"
        )
        self.learnings: dict[str, Learning] = {}
        self._load()

    def _load(self):
        try:
            path = Path(self.store_path)
            if path.exists():
                with open(path, "r") as f:
                    data = json.load(f)
                    self.learnings = {k: Learning(**v) for k, v in data.items()}
        except Exception as e:
            log.warning(f"Failed to load learnings: {e}")
            self.learnings = {}

    def _save(self):
        try:
            path = Path(self.store_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            data = {
                k: {
                    "task_pattern": v.task_pattern,
                    "failure_type": v.failure_type,
                    "solution": v.solution,
                    "success_rate": v.success_rate,
                    "usage_count": v.usage_count,
                    "created_at": v.created_at,
                    "last_used": v.last_used,
                }
                for k, v in self.learnings.items()
            }
            with open(path, "w") as f:
                json.dump(data, f, indent=2)
        except Exception as e:
            log.warning(f"Failed to save learnings: {e}")

    def store(self, context: FailureContext, diagnosis: Diagnosis, success: bool):
        key = f"{diagnosis.category}:{context.signature}"
        if key in self.learnings:
            learning = self.learnings[key]
            learning.usage_count += 1
            learning.last_used = time.time()
            learning.success_rate = 0.8 * learning.success_rate + 0.2 * (1.0 if success else 0.0)
        else:
            self.learnings[key] = Learning(
                task_pattern=context.task[:200],
                failure_type=diagnosis.category,
                solution=diagnosis.suggested_fixes[0] if diagnosis.suggested_fixes else "",
                success_rate=1.0 if success else 0.0,
                usage_count=1,
            )
        self._save()

    def recall(self, task: str, failure_type: str = None) -> Optional[Learning]:
        candidates = []
        for key, learning in self.learnings.items():
            if failure_type and failure_type not in key:
                continue
            task_words = set(task.lower().split())
            pattern_words = set(learning.task_pattern.lower().split())
            overlap = len(task_words & pattern_words) / max(len(task_words), 1)
            if overlap > 0.3 and learning.success_rate > 0.5:
                candidates.append((overlap * learning.success_rate, learning))
        if candidates:
            candidates.sort(key=lambda x: x[0], reverse=True)
            return candidates[0][1]
        return None


class SelfEvolvingAgent:
    """Agent wrapper that automatically learns and improves."""

    MAX_RETRIES = 3

    def __init__(self, run_fn: Callable[..., Awaitable], notify_fn: Callable[..., Awaitable] = None):
        self.run_fn = run_fn
        self.notify_fn = notify_fn
        self.store = LearningStore()
        self.diagnoser = FailureDiagnoser()
        self.improver = PromptImprover()

    async def execute(self, task: str, project: dict, prompt: str, **kwargs) -> tuple[bool, str, dict]:
        current_prompt = prompt
        iteration = 0

        learning = self.store.recall(task)
        if learning:
            log.info(f"Applying learning ({text_tag(learning.solution)})")
            current_prompt = f"LEARNED: {learning.solution}\n\n{current_prompt}"

        while iteration < self.MAX_RETRIES:
            iteration += 1
            start_time = time.time()

            try:
                result = await self.run_fn(task=task, project=project, prompt=current_prompt, **kwargs)

                if self._is_failure(result):
                    raise RuntimeError(self._extract_error(result))

                if iteration > 1:
                    context = FailureContext(task=task, error_type="recovered", error_message="", iteration=iteration)
                    diagnosis = Diagnosis(root_cause="Recovered", category="recovered", confidence=1.0, suggested_fixes=[], should_retry=False)
                    self.store.store(context, diagnosis, success=True)

                return True, result, {"iterations": iteration}

            except Exception as e:
                elapsed_ms = int((time.time() - start_time) * 1000)
                context = FailureContext(
                    task=task,
                    error_type=type(e).__name__,
                    error_message=str(e),
                    time_spent_ms=elapsed_ms,
                    iteration=iteration,
                    project_id=project.get("id", ""),
                )

                diagnosis = self.diagnoser.diagnose(context)
                log.info(f"Iteration {iteration} failed: {diagnosis.category}")

                if not diagnosis.should_retry or iteration >= self.MAX_RETRIES:
                    self.store.store(context, diagnosis, success=False)
                    return False, str(e), {"iterations": iteration, "diagnosis": diagnosis.root_cause}

                improvement = self.improver.generate_improvement(diagnosis, context)
                current_prompt = improvement.content + "\n\n" + current_prompt

                if self.notify_fn:
                    fix_msg = diagnosis.suggested_fixes[0] if diagnosis.suggested_fixes else "improved approach"
                    await self.notify_fn(f"🔄 Retrying ({iteration + 1}/{self.MAX_RETRIES})...\n_{fix_msg}_")

                if diagnosis.retry_strategy == "wait_and_retry":
                    await self._sleep(30)
                else:
                    await self._sleep(2)

        return False, "Max retries exceeded", {"iterations": iteration}

    def _is_failure(self, result) -> bool:
        if result is None:
            return True
        if isinstance(result, str):
            indicators = ["failed", "error", "timeout", "blocked", "empty"]
            return any(i in result.lower() for i in indicators) and len(result) < 200
        if isinstance(result, dict):
            return result.get("blocked") or result.get("error")
        return False

    def _extract_error(self, result) -> str:
        if isinstance(result, str):
            return result
        if isinstance(result, dict):
            return result.get("error") or result.get("message") or str(result)
        return str(result)

    async def _sleep(self, seconds: int):
        import asyncio
        await asyncio.sleep(seconds)


def wrap_with_self_evolution(run_fn: Callable, notify_fn: Callable = None) -> SelfEvolvingAgent:
    """Wrap any async run function with self-evolution capabilities."""
    return SelfEvolvingAgent(run_fn, notify_fn)
