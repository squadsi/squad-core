"""
memory/pattern_extractor.py — Recurring Pattern Extractor

Mines completed task history to identify:
  - Recurring task types (bug_fix, feature, refactor, …)
  - Preferred solution approaches ("always use repository pattern")
  - Rejected approaches ("avoid direct DB queries in controllers")
  - Codebase conventions ("all routes registered in routes/__init__.py")

Runs after every N task completions or on demand.
Stores results in tenant_patterns DB table.
"""
from __future__ import annotations

import json
import re

# Run extraction every this many completed tasks
EXTRACTION_INTERVAL = 5

# Minimum history needed before extraction is useful
MIN_HISTORY_FOR_EXTRACTION = 3


# ── Task type classifier (lightweight) ────────────────────────────────────

_TASK_TYPE_KEYWORDS = {
    "bug_fix":    ["fix", "bug", "error", "crash", "exception", "broken", "not working", "issue", "fail"],
    "feature":    ["add", "implement", "create", "build", "new feature", "support", "enable"],
    "refactor":   ["refactor", "clean", "restructure", "rename", "reorganize", "move", "extract"],
    "performance":["slow", "performance", "optimize", "latency", "speed", "timeout", "memory"],
    "security":   ["security", "vulnerability", "permission", "xss", "injection", "csrf", "secret", "leak", "exploit", "sanitize"],
    "test":       ["test", "coverage", "spec", "unit", "integration", "e2e"],
    "docs":       ["document", "readme", "comment", "docstring", "description"],
}


# Tie-breaking priority — more specific types beat generic ones
_TASK_TYPE_PRIORITY = {
    "security": 8, "performance": 7, "test": 6,
    "refactor": 5, "feature": 4, "bug_fix": 3, "docs": 2, "general": 1,
}


def classify_task_type(task_text: str) -> str:
    """Classify task type. LLM primary (handles multi-concern, synonyms), keyword fallback."""
    # Try LLM first — handles "payment API crashes on null auth token" correctly
    try:
        from claude_runner import _get_litellm_model, model_out_limit, quick_llm
        _pe1_model, _ = _get_litellm_model("classification")
        result = quick_llm(
            messages=[{"role": "user", "content": (
                f"Classify this task into ONE primary type: bug_fix, feature, refactor, performance, security, test, docs\n"
                f"Reply with ONLY the type, nothing else.\n\n{task_text[:300]}"
            )}],
            task_type="classification", max_tokens=model_out_limit(_pe1_model),
        ).strip().lower().replace('"', '').replace("'", "")
        valid = {"bug_fix", "feature", "refactor", "performance", "security", "test", "docs"}
        if result in valid:
            return result
    except Exception:
        pass

    # Fallback: keyword matching
    lower = task_text.lower()
    scores = {}
    for ttype, keywords in _TASK_TYPE_KEYWORDS.items():
        scores[ttype] = sum(1 for kw in keywords if kw in lower)
    max_score = max(scores.values())
    if max_score == 0:
        return "general"
    candidates = [t for t, s in scores.items() if s == max_score]
    return max(candidates, key=lambda t: _TASK_TYPE_PRIORITY.get(t, 0))


# ── Extraction entry point ─────────────────────────────────────────────────

def extract_and_store(
    tenant_id: str,
    workspace_id: str = "",
    project_id: str = "",
    force: bool = False,
) -> int:
    """
    Mine the workspace task history and store discovered patterns.
    Returns the number of new/updated patterns written.

    Runs automatically every EXTRACTION_INTERVAL completed tasks unless force=True.
    """
    try:
        import db
        entries = db.get_workspace_memory_entries(workspace_id, limit=100) if workspace_id else []
        if len(entries) < MIN_HISTORY_FOR_EXTRACTION:
            return 0

        # Only run every EXTRACTION_INTERVAL tasks unless forced
        if not force:
            count = db.count_workspace_memory(workspace_id) if workspace_id else 0
            if count % EXTRACTION_INTERVAL != 0:
                return 0

        # Try LLM extraction first, fall back to heuristic
        patterns = _extract_with_llm(entries, tenant_id) or _extract_heuristic(entries)
        if not patterns:
            return 0

        written = 0
        for p in patterns:
            pattern_text = p.get("pattern", "").strip()
            task_type    = p.get("task_type", "general")
            if not pattern_text or len(pattern_text) < 15:
                continue
            db.upsert_tenant_pattern(
                tenant_id=tenant_id,
                pattern=pattern_text,
                task_type=task_type,
                project_id=project_id,
                workspace_id=workspace_id,
            )
            written += 1

        if written:
            print(f"[pattern_extractor] {written} patterns stored for tenant {tenant_id[:8]}", flush=True)
        return written

    except Exception as e:
        print(f"[pattern_extractor] extraction error: {e}", flush=True)
        return 0


def _extract_with_llm(entries: list[dict], tenant_id: str) -> list[dict] | None:
    """Use Haiku to extract patterns from task history. Returns None on failure."""
    try:
        from claude_runner import model_out_limit
        from v2.api_client import get_anthropic_client

        client, model, _ = get_anthropic_client("metadata")
        if not client:
            return None

        # Build a compact history summary for the LLM
        history_lines = []
        for e in entries[:30]:  # last 30 tasks
            task_type = classify_task_type(e.get("task_summary", ""))
            history_lines.append(
                f"- [{task_type}] {e.get('task_summary', '')}: "
                f"{e.get('solution', '')[:200]}"
                + (f" | Patterns: {'; '.join(e.get('patterns_learned') or [])[:200]}" if e.get('patterns_learned') else "")
            )

        history_text = "\n".join(history_lines)

        prompt = f"""You are analyzing a software team's completed task history.
Extract reusable patterns — insights that would help the AI agent work better on future tasks in this codebase.

## Task History (most recent first):
{history_text}

## Output (JSON array only, no markdown):
[
  {{"task_type": "bug_fix|feature|refactor|performance|security|general", "pattern": "specific actionable insight"}},
  ...
]

Rules:
- Patterns must be specific and actionable (not generic like "write good code")
- Include codebase conventions, architectural decisions, preferred libraries, gotchas
- Maximum 10 patterns
- Skip patterns with fewer than 2 supporting examples from the history
- Focus on what would genuinely help the AI avoid mistakes on future tasks
"""

        response = client.messages.create(
            model=model,
            max_tokens=model_out_limit(model),
            temperature=0,
            messages=[{"role": "user", "content": prompt}],
        )

        text = response.content[0].text.strip()
        if "```json" in text:
            text = text.split("```json")[1].split("```")[0].strip()
        elif "```" in text:
            text = text.split("```")[1].split("```")[0].strip()

        return json.loads(text)

    except Exception as e:
        print(f"[pattern_extractor] LLM extraction failed: {e}", flush=True)
        return None


def _extract_heuristic(entries: list[dict]) -> list[dict]:
    """
    Heuristic extraction when LLM is unavailable.
    Aggregates patterns_learned fields from task history.
    """
    pattern_counts: dict[str, int] = {}
    pattern_types:  dict[str, str] = {}

    for e in entries:
        task_type = classify_task_type(e.get("task_summary", ""))
        for p in (e.get("patterns_learned") or []):
            p = p.strip()
            if len(p) < 15:
                continue
            # Normalize for deduplication
            key = re.sub(r'\s+', ' ', p.lower())[:200]
            pattern_counts[key] = pattern_counts.get(key, 0) + 1
            if key not in pattern_types:
                pattern_types[key] = task_type

    # Only keep patterns seen at least twice (corroboration)
    result = []
    for key, count in sorted(pattern_counts.items(), key=lambda x: -x[1]):
        if count >= 2:
            result.append({"task_type": pattern_types[key], "pattern": key})

    return result[:10]


# ── Context block for injection ────────────────────────────────────────────

def get_pattern_context(
    tenant_id: str,
    workspace_id: str = "",
    project_id: str = "",
    task_text: str = "",
    max_patterns: int = 8,
) -> str:
    """
    Return a formatted block of relevant patterns for injection into agent context.
    Returns empty string if no patterns available.
    """
    try:
        import db

        # Detect task type for relevance filtering
        task_type = classify_task_type(task_text) if task_text else ""

        patterns = db.get_tenant_patterns(
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            project_id=project_id,
            min_confidence=0.3,
            limit=max_patterns * 2,
        )
        if not patterns:
            return ""

        # Prefer patterns matching the current task type
        if task_type:
            typed   = [p for p in patterns if p.get("task_type") == task_type]
            general = [p for p in patterns if p.get("task_type") != task_type]
            ordered = (typed + general)[:max_patterns]
        else:
            ordered = patterns[:max_patterns]

        if not ordered:
            return ""

        lines = ["## Learned Patterns (from past tasks in this workspace)", ""]
        for p in ordered:
            confidence_pct = int(p.get("confidence", 0) * 100)
            occurrences    = p.get("occurrences", 1)
            lines.append(
                f"- [{p.get('task_type', 'general')} · {confidence_pct}% · {occurrences}×] {p['pattern']}"
            )

        lines.append("")
        lines.append("> Apply these patterns when relevant. Do not contradict them without good reason.")
        return "\n".join(lines)

    except Exception as e:
        print(f"[pattern_extractor] get_pattern_context error: {e}", flush=True)
        return ""
