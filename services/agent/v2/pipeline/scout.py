"""
Agent 1: SCOUT — File Extraction + Verification

Purpose: Extract file list from the approved analysis, verify files exist,
find any MISSING files (interface implementations).

Model: Sonnet (needs to understand code relationships)
Tools: read_file, bash (grep/find)

The analysis ALREADY lists the files. Scout's job is:
1. Parse the file list from analysis text
2. Verify each file exists in the repo
3. Find missing interface implementations
4. Return ordered file map (interfaces → services → controllers)
"""

import json
import os
import re

from claude_runner import model_out_limit as _model_out_limit
from workspace.safe_subprocess import safe_run

SCOUT_PROMPT = """You are a code file finder. The approved analysis below lists files that need to change.

## Your Job
1. Extract EVERY file path mentioned in the analysis
2. Use tools to verify each file exists and find the exact line numbers
3. Check: if an interface gets a new method, find ALL classes that implement it
4. Return the complete file list as JSON

## Analysis
{analysis}

## CRITICAL
- The analysis already tells you what files to change. EXTRACT them, don't search from scratch.
- If the analysis mentions adding a method to an interface, grep for all classes that implement it:
  `grep -rn "class.*:.*InterfaceName" --include="*.cs"` or similar
- Order: interfaces FIRST, then service implementations, then controllers, then frontend

## Output (JSON array, no explanation)
```json
[
  {{
    "path": "exact/path/to/file.ext",
    "lines": [42],
    "action": "add_method",
    "description": "what to do",
    "current_code": "",
    "dependencies": []
  }}
]
```
"""


def run_scout(
    task: str,
    analysis: str,
    project_context: str,
    cwd: str,
    client,
    model: str,
) -> list[dict]:
    """
    Extract file list from the approved analysis. ONLY files listed in the plan.
    """
    # Parse files from the "Files to Change" / "File:" sections ONLY
    _direct = _extract_files_from_text(analysis, cwd)
    if _direct:
        print(f"[scout] Extracted {len(_direct)} files from approved plan — using these ONLY", flush=True)
        return _direct

    # Fallback: use LLM to extract (only if regex found nothing)
    prompt = SCOUT_PROMPT.replace("{analysis}", analysis[:10000])

    tools = [
        {
            "name": "read_file",
            "description": "Read a file to verify it exists and check contents.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "offset": {"type": "integer", "default": 1},
                    "limit": {"type": "integer", "default": 200},
                },
                "required": ["path"],
            },
        },
        {
            "name": "bash",
            "description": "Run grep/find to search for files and patterns.",
            "input_schema": {
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
            },
        },
    ]

    messages = [{"role": "user", "content": f"Extract ALL files from the analysis above and verify they exist. Find any missing interface implementations.\n\nTask: {task[:2000]}"}]
    final_text = ""

    for _round in range(12):
        try:
            resp = client.messages.create(
                # Output cap per-model. Hardcoded 4096 truncates scout's
                # file-extraction output on large repos (many candidate
                # files + cross-file analysis). Same anti-pattern that
                # bit discovery (2026-05-26 audit). model_out_limit
                # picks the right ceiling per model: Sonnet 4.6 → 64K,
                # DeepSeek-v4-pro → 384K, etc.
                model=model,
                max_tokens=_model_out_limit(model),
                system=prompt,
                tools=tools, messages=messages,
            )
        except Exception as e:
            print(f"[scout] LLM error: {e}", flush=True)
            break

        texts = [b.text for b in resp.content if hasattr(b, "text") and b.text]
        tool_blocks = [b for b in resp.content if b.type == "tool_use"]

        if texts:
            final_text = "\n".join(texts)
        if resp.stop_reason == "end_turn" or not tool_blocks:
            break

        messages.append({"role": "assistant", "content": resp.content})
        tool_results = []
        for tb in tool_blocks:
            result = _exec_scout_tool(tb.name, tb.input, cwd)
            tool_results.append({"type": "tool_result", "tool_use_id": tb.id, "content": result[:3000]})
        messages.append({"role": "user", "content": tool_results})

    _parsed = _parse_file_map(final_text)

    # If LLM also failed, fall back to direct extraction even if incomplete
    if not _parsed and _direct:
        return _direct

    return _parsed


def _extract_files_from_text(text: str, cwd: str) -> list[dict]:
    """
    Extract file paths from the CHANGES section of the analysis/plan only.
    Ignores files mentioned in context/call-chain/impact sections.
    """
    files = []
    seen = set()

    # Try to isolate only the changes section
    _changes_text = text
    for _marker in ["## Files to Change", "## Changes", "## Change Plan", "# Execution Diffs", "## Backend Changes", "━━━ FILE:"]:
        if _marker in text:
            _changes_text = text[text.index(_marker):]
            break

    # Match ALL variations of file references in markdown:
    # File: `path` | **File:** `path` | ### File: path | ━━━ FILE: path ━━━
    # Also match: - `path/file.cs` — description (common in impact lists)
    patterns = [
        r'━━━\s*FILE:\s*([^\s━]+\.\w+)',
        r'\*{0,2}File:?\*{0,2}\s*:?\s*[`*]*([A-Za-z][\w./\\-]+\.\w{1,5})',
        r'[-•]\s*[`*]*([A-Za-z][\w./\\-]+\.\w{1,5})[`*]*\s*[—-]',
    ]

    for pattern in patterns:
        for match in re.finditer(pattern, _changes_text):
            path = match.group(1).strip()
            if path in seen:
                continue
            full = os.path.join(cwd, path.lstrip("/"))
            if os.path.isfile(full):
                seen.add(path)

                # Determine action from context
                _ctx = text[max(0, match.start()-200):match.end()+200].lower()
                if "add" in _ctx or "new" in _ctx:
                    action = "add_method"
                elif "change" in _ctx or "modify" in _ctx or "update" in _ctx:
                    action = "edit_existing"
                else:
                    action = "edit_existing"

                # Extract description from surrounding text
                _desc_match = re.search(r'(?:—|:)\s*(.+?)(?:\n|$)', text[match.end():match.end()+200])
                desc = _desc_match.group(1).strip()[:100] if _desc_match else ""

                files.append({
                    "path": path,
                    "lines": [],
                    "action": action,
                    "description": desc,
                    "current_code": "",
                    "dependencies": [],
                })

    # Sort: interfaces first, then services, then controllers
    def _sort(f):
        p = f["path"].lower()
        if "interface" in p or p.startswith("i") and p[1:2].isupper():
            return 0
        if "service" in p and "interface" not in p:
            return 1
        if "controller" in p:
            return 2
        return 3
    files.sort(key=_sort)

    # DO NOT auto-expand file list — only use files from the approved plan
    # The analysis already identified all needed files. Adding more = scope creep.

    return files


def _exec_scout_tool(name: str, inputs: dict, cwd: str) -> str:
    """Execute a read-only tool."""
    try:
        if name == "read_file":
            path = inputs.get("path", "")
            full = os.path.join(cwd, path.lstrip("/"))
            if not os.path.isfile(full):
                return f"File not found: {path}"
            with open(full, "r", errors="replace") as f:
                lines = f.readlines()
            offset = max(0, int(inputs.get("offset", 1)) - 1)
            limit = int(inputs.get("limit", 200))
            chunk = lines[offset:offset + limit]
            numbered = [f"{offset + i + 1}: {l}" for i, l in enumerate(chunk)]
            return "".join(numbered)[:4000]

        elif name == "bash":
            cmd = inputs.get("command", "")
            dangerous = ["rm ", "mv ", "> ", ">>", "dd ", "chmod", "write", "edit", "sed -i"]
            if any(d in cmd for d in dangerous):
                return "Blocked: read-only mode"
            result = safe_run(cmd, shell=True, cwd=cwd, deadline_seconds=600)
            return __import__("utils.tool_output", fromlist=["clip"]).clip(result.stdout + result.stderr, 3000)  # tail kept

    except Exception as e:
        return f"Error: {e}"
    return "Unknown tool"


def _parse_file_map(text: str) -> list[dict]:
    """Parse scout output into structured file map."""
    clean = text.strip()
    if "```json" in clean:
        clean = clean.split("```json")[1].split("```")[0].strip()
    elif "```" in clean:
        clean = clean.split("```")[1].split("```")[0].strip()

    try:
        result = json.loads(clean)
        if isinstance(result, list):
            return result
    except json.JSONDecodeError:
        pass

    match = re.search(r'\[[\s\S]*\]', text)
    if match:
        try:
            return json.loads(match.group())
        except json.JSONDecodeError:
            pass

    print("[scout] Could not parse file map", flush=True)
    return []
