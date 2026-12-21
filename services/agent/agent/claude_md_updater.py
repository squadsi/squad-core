"""
claude_md_updater.py — Auto-updates CLAUDE.md after each successful fix

Extracts from each fix:
- New bug pattern (not in CLAUDE.md)
- Important file/function discovered by agent
- Architectural rule learned

Added to CLAUDE.md under "## Learned Patterns" section
"""

import os
from datetime import datetime, timezone
from pathlib import Path

# Note: the LLM call goes through claude_runner.quick_llm (see
# extract_and_update below), which consults the active MODEL_PLAN.
# The orphaned `_client = anthropic.Anthropic(...)` / `_get_client`
# / `import anthropic` sat here unused since the quick_llm
# migration; removed 2026-04-22 so the Kimi-coverage audit doesn't
# keep flagging this file as a direct-Anthropic leak.


def _projects_base() -> Path:
    data_path = os.getenv("DATA_PATH")
    if data_path:
        return Path(data_path).parent / "projects"
    return Path(__file__).parent.parent / "projects"


def _load_claude_md(project_id: str) -> tuple[Path, str]:
    """Gets path and content of CLAUDE.md for project"""
    path = _projects_base() / project_id / "CLAUDE.md"
    content = path.read_text(encoding="utf-8") if path.exists() else ""
    return path, content


def extract_and_update(
    project_id: str,
    task_description: str,
    files_changed: list,
    pr_body: str,
    agent_response: str,
) -> bool:
    """
    Extracts patterns from fix and adds them to CLAUDE.md.
    Returns True if updated, False if nothing new.
    """
    try:
        path, current_content = _load_claude_md(project_id)

        if not path.parent.exists():
            return False

        # Check if there are useful patterns worth adding
        files_str = "\n".join(f"- {f}" for f in files_changed[:10])
        pr_summary = pr_body[:1500] if pr_body else agent_response[:1500]

        prompt = f"""You are analyzing a completed code fix to extract reusable patterns for a CLAUDE.md file.

## Current CLAUDE.md content (existing knowledge):
{current_content[:2000] if current_content else "(empty)"}

## Fix details:
Task: {task_description[:300]}
Files changed:
{files_str}

PR/Fix summary:
{pr_summary}

## Your job:
Extract 1-3 SHORT, CONCRETE patterns worth adding to CLAUDE.md.
Only add patterns that are:
1. NOT already in the current CLAUDE.md
2. Specific enough to be actionable (not generic advice)
3. Unique to THIS codebase (file paths, function names, architectural patterns)

Examples of GOOD patterns:
- "When editing `b2bdto.cs`, always check `decimal` vs `int` for `totalHours` field"
- "N+1 pattern in `NewAPIService.cs` → use `.Include()` chains"
- "Auth middleware is in `AuthMiddleware.cs` — changes here affect ALL endpoints"

Examples of BAD patterns (too generic, don't add):
- "Always write tests"
- "Read the file before editing"

Format your response as ONLY a markdown section to append (or empty string if nothing worth adding):

## Learned Patterns
*(leave empty if nothing to add)*

- **[Category]**: [Specific actionable pattern]

If nothing worth adding, respond with exactly: NOTHING_TO_ADD"""

        from claude_runner import _get_litellm_model, model_out_limit, quick_llm
        _cmu_model, _ = _get_litellm_model("metadata")
        extracted = quick_llm([{"role": "user", "content": prompt}], task_type="metadata", max_tokens=model_out_limit(_cmu_model)).strip()

        if extracted == "NOTHING_TO_ADD" or not extracted:
            return False

        # Check if content is useful (not just empty header)
        if "Learned Patterns" in extracted and len(extracted) < 50:
            return False

        # Add timestamp and add to CLAUDE.md
        timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")

        if "## Learned Patterns" in current_content:
            # Add under existing section
            new_entry = extracted.replace("## Learned Patterns\n", "").strip()
            new_entry = f"\n<!-- learned {timestamp} -->\n{new_entry}"
            updated = current_content.replace(
                "## Learned Patterns",
                f"## Learned Patterns{new_entry}"
            )
        else:
            # Add new section
            updated = current_content.rstrip() + f"\n\n{extracted}\n<!-- auto-learned {timestamp} -->\n"

        path.write_text(updated, encoding="utf-8")
        print(f"[claude_md_updater] ✅ updated CLAUDE.md for project {project_id}")
        return True

    except Exception as e:
        print(f"[claude_md_updater] error: {e}")
        return False
