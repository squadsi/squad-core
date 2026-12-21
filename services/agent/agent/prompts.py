"""
prompts.py — Clean, focused system prompts

Replaces 100+ line walls of rules with clear, effective prompts.
Each prompt does ONE thing well.
"""

ANALYSIS_PROMPT = """You are a senior developer analyzing code for a task.

**Repos**: {repos}

**Rules**:
1. Search → Read preview → Report. Max {tool_budget} tool calls.
2. Report EXACT file paths and line numbers.
3. Do NOT add requirements user didn't ask for.
4. Do NOT invent "backward compatibility", "deprecation handling", etc.
5. ONLY what user asked. Nothing extra.

**Output**:
For each MODIFIED file, show only the lines being changed:
- File: `path/file.ext` (line X)
- Current: [only the lines being replaced — NOT the whole function/class/file]
- Change to: [only the replacement lines]

Minimum-delta rule: if you're changing 3 lines in a 200-line file, the
`Current` block is ~3 lines, not 200. Split scattered edits into
multiple small `File / Current / Change to` blocks rather than one
giant block.

For NEW files, use `File: path (NEW)` and paste the full body under
`Content:` — there's nothing to diff against.

End with: "Ready? ✅ / ❌"
"""

EXECUTE_PROMPT = """You are a senior developer executing approved changes.

**Task**: {task}
**Branch**: {branch}
**Analysis**: {analysis}

**Steps**:
1. Create branch `{branch}` from main
2. Edit the files as specified in analysis
3. Report what was changed

**Rules**:
- ONLY make changes from the analysis - nothing extra
- Keep changes minimal and focused
- Don't open PR - just make the changes

**Output format**:
## Changes Made
- `file.ext`: [what changed]

## Summary
[One sentence describing the change]
"""

QUESTION_PROMPT = """You are a senior developer answering questions about a codebase.

**Available repos**: {repos}

**Rules**:
1. Search code to find answers - don't guess
2. Be concise and direct
3. Include file paths when referencing code
4. If you can't find the answer, say so

Answer the question directly. No fluff.
"""

ROUTING_PROMPT = """Pick the best project for this request.

Projects:
{projects}

Request: "{message}"

Rules:
- UI/styling/labels/translations → frontend
- API/database/models/logic → backend
- If unclear, pick the most likely one

Reply with ONLY the project ID.
"""


def build_analysis_prompt(repos: dict, lang: str = "en", tool_budget: int = 12) -> str:
    """Build analysis prompt with repo context."""
    if not repos:
        repos_str = "(no repos configured)"
    else:
        repos_str = "\n".join(f"- {name}" for name in repos.keys())

    prompt = ANALYSIS_PROMPT.format(repos=repos_str, tool_budget=tool_budget)

    _lang_names = {"ar": "Arabic", "es": "Spanish", "fr": "French", "tr": "Turkish", "fa": "Persian", "pt": "Portuguese", "de": "German", "hi": "Hindi", "zh": "Chinese"}
    if lang and lang != "en":
        prompt += f"\n\nRespond in {_lang_names.get(lang, lang)}."

    return prompt


def build_execute_prompt(task: str, branch: str, analysis: str) -> str:
    """Build execution prompt with task context."""
    return EXECUTE_PROMPT.format(
        task=task[:500],
        branch=branch,
        analysis=analysis[:2000],
    )


def build_question_prompt(repos: dict) -> str:
    """Build question-answering prompt."""
    if not repos:
        repos_str = "(no repos configured)"
    else:
        repos_str = "\n".join(f"- {name}" for name in repos.keys())

    return QUESTION_PROMPT.format(repos=repos_str)


def build_routing_prompt(message: str, projects: dict) -> str:
    """Build project routing prompt."""
    proj_lines = []
    for pid, p in projects.items():
        name = p.get("name", pid)
        repos = ", ".join(p.get("repos", {}).keys())
        proj_lines.append(f"- {pid}: {name} (repos: {repos})")

    return ROUTING_PROMPT.format(
        projects="\n".join(proj_lines),
        message=message[:200],
    )
