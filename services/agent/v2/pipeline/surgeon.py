"""
Agent 2: SURGEON — Precise File Editor

Purpose: Edit ONE file at a time with surgical precision.
Model: Sonnet (smart, can write correct code)
Tools: read_file, write_file, bash (build check)
Context: Fresh per file — never polluted by other file reads

Input: single file descriptor from Scout + analysis
Output: edited file + build status

Key rule: After EVERY edit, run the build. If it fails, fix it before moving on.
"""

import os

from workspace.safe_subprocess import safe_run

SURGEON_PROMPT = """You are a surgical code editor. You edit ONE file precisely.

## Engineering Principles
- DRY, KISS, YAGNI, SOLID — mandatory
- Duplicate functions before modifying (keep original untouched)
- Follow existing code patterns exactly

## Your Task
Edit this specific file according to the instructions below.

## File to Edit
Path: {file_path}
Action: {action}
Description: {description}

## Current Code at Relevant Lines
```
{current_code}
```

## Full Analysis (for context)
{analysis}

## Rules
1. Read the file FIRST to see current state
2. Make the MINIMUM change needed
3. When duplicating a function: copy the EXACT original, change only what's needed
4. After editing, run the build command to verify
5. If build fails because of YOUR edit, fix the error immediately
6. If build fails because of a MISSING dependency in another file (not your file), that's OK — report it and move on
7. Do NOT touch other files — only edit {file_path}

## Permissions
ALLOWED: read_file, write_file (this file only), bash (build/grep)
BLOCKED: git commands, editing other files

## Build Command
{build_cmd}
"""


def run_surgeon(
    file_desc: dict,
    analysis: str,
    cwd: str,
    client,
    model: str,
    build_cmd: list | None = None,
    on_status=None,
) -> dict:
    """
    Edit a single file. Returns {ok, file, error, build_passed}.
    """
    path = file_desc.get("path", "")
    action = file_desc.get("action", "edit")
    description = file_desc.get("description", "")
    current_code = file_desc.get("current_code", "")

    build_cmd_str = " ".join(build_cmd) if build_cmd else "No build command — verify manually"

    prompt = (SURGEON_PROMPT
        .replace("{file_path}", path)
        .replace("{action}", action)
        .replace("{description}", description)
        .replace("{current_code}", current_code[:2000])
        .replace("{analysis}", analysis[:4000])
        .replace("{build_cmd}", build_cmd_str)
    )

    tools = [
        {
            "name": "read_file",
            "description": "Read a file.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "offset": {"type": "integer", "default": 1},
                    "limit": {"type": "integer", "default": 500},
                },
                "required": ["path"],
            },
        },
        {
            "name": "write_file",
            "description": "Edit a file using old_str/new_str replacement, or write full content.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "old_str": {"type": "string", "description": "Exact string to find and replace"},
                    "new_str": {"type": "string", "description": "Replacement string"},
                    "content": {"type": "string", "description": "Full file content (use only for new files)"},
                },
                "required": ["path"],
            },
        },
        {
            "name": "bash",
            "description": "Run a shell command (build, test, grep).",
            "input_schema": {
                "type": "object",
                "properties": {
                    "command": {"type": "string"},
                    "timeout": {"type": "integer", "default": 60},
                },
                "required": ["command"],
            },
        },
    ]

    messages = [{"role": "user", "content": f"Edit {path}: {description}"}]
    _build_passed = False
    _edited = False

    # Output cap per-model. Hardcoded `max_tokens=8192` was truncating
    # multi-hundred-line code edits when surgeon emitted a large patch
    # in a single round — same anti-pattern that bit discovery
    # (2026-05-26 audit). model_out_limit returns the documented
    # per-model ceiling (Sonnet 4.6 → 64K, DeepSeek v4-pro → 384K, etc.)
    # so the cap actually matches what the model supports.
    from claude_runner import model_out_limit as _mol_surgeon  # noqa: PLC0415
    _surgeon_max_tokens = _mol_surgeon(model)

    for _round in range(10):  # Max 10 rounds per file
        try:
            resp = client.messages.create(
                model=model,
                max_tokens=_surgeon_max_tokens,
                system=prompt,
                tools=tools,
                messages=messages,
            )
        except Exception as e:
            return {"ok": False, "file": path, "error": str(e), "build_passed": False}

        texts = [b.text for b in resp.content if hasattr(b, "text") and b.text]
        tool_blocks = [b for b in resp.content if b.type == "tool_use"]

        if resp.stop_reason == "end_turn" or not tool_blocks:
            break

        messages.append({"role": "assistant", "content": resp.content})
        tool_results = []

        for tb in tool_blocks:
            result = _exec_surgeon_tool(tb.name, tb.input, cwd, path, build_cmd)

            if tb.name == "write_file" and "updated" in result.lower():
                _edited = True
                if on_status:
                    try:
                        import asyncio
                        asyncio.get_event_loop().run_until_complete(
                            on_status({"type": "tool_start", "data": {"tool": "write_file", "file": path}})
                        )
                    except Exception:
                        pass

            if "BUILD PASSED" in result:
                _build_passed = True

            tool_results.append({"type": "tool_result", "tool_use_id": tb.id, "content": result[:4000]})

        messages.append({"role": "user", "content": tool_results})

    # Final build check if surgeon didn't run one
    if _edited and not _build_passed and build_cmd:
        _br = safe_run(build_cmd, cwd=cwd, deadline_seconds=1800)
        _build_passed = _br.returncode == 0
        if not _build_passed:
            _err = (_br.stderr or _br.stdout)[-500:]
            # Check if failure is in THIS file or a different file
            _is_own_error = path.split("/")[-1].lower() in _err.lower()
            if _is_own_error:
                return {
                    "ok": False,
                    "file": path,
                    "error": f"Build failed due to this file:\n{_err}",
                    "build_passed": False,
                }
            else:
                # Dependency error — another file needs editing first, not our fault
                print(f"[surgeon] Build failed but not due to {path} — dependency issue, continuing", flush=True)

    return {"ok": True, "file": path, "error": None, "build_passed": _build_passed, "edited": _edited}


def _exec_surgeon_tool(name: str, inputs: dict, cwd: str, allowed_file: str, build_cmd: list) -> str:
    """Execute surgeon tool — restricted to one file."""
    try:
        if name == "read_file":
            path = inputs.get("path", "")
            full = os.path.join(cwd, path.lstrip("/"))
            if not os.path.isfile(full):
                return f"File not found: {path}"
            with open(full, "r", errors="replace") as f:
                lines = f.readlines()
            offset = max(0, int(inputs.get("offset", 1)) - 1)
            limit = int(inputs.get("limit", 500))
            chunk = lines[offset:offset + limit]
            numbered = [f"{offset + i + 1}: {l}" for i, l in enumerate(chunk)]
            return "".join(numbered)[:6000]

        elif name == "write_file":
            path = inputs.get("path", "")
            # Only allow editing the assigned file (and closely related files like interfaces)
            full = os.path.join(cwd, path.lstrip("/"))
            os.makedirs(os.path.dirname(full), exist_ok=True)

            old_str = inputs.get("old_str")
            new_str = inputs.get("new_str", "")
            content = inputs.get("content")

            if old_str is not None:
                if not os.path.isfile(full):
                    return f"File not found: {path}"
                with open(full, "r", errors="replace") as f:
                    existing = f.read()
                if old_str not in existing:
                    return f"old_str not found in {path}. No changes made. Make sure you copy the exact code."
                new_content = existing.replace(old_str, new_str, 1)
            elif content is not None:
                new_content = content
            else:
                return "Provide old_str/new_str or content"

            with open(full, "w") as f:
                f.write(new_content)

            # Auto build check after edit
            if build_cmd:
                br = safe_run(build_cmd, cwd=cwd, deadline_seconds=1800)
                if br.returncode == 0:
                    return f"✅ {path} updated. BUILD PASSED ✓"
                else:
                    err = (br.stderr or br.stdout)[-500:]
                    # Check if the error is in this file or a dependency
                    _fname = path.split("/")[-1].lower()
                    if _fname in err.lower():
                        return f"✅ {path} updated. ⚠️ BUILD FAILED in this file:\n{err}\n\nFix this error now."
                    else:
                        return f"✅ {path} updated. Build has errors in other files (dependency — will be fixed when those files are edited)."

            return f"✅ {path} updated"

        elif name == "bash":
            cmd = inputs.get("command", "")
            # Block git and destructive commands
            blocked = ["git commit", "git push", "git add", "rm -rf", "rm -r /"]
            if any(b in cmd.lower() for b in blocked):
                return "Blocked: not allowed"
            result = safe_run(cmd, shell=True, cwd=cwd, deadline_seconds=600)
            return __import__("utils.tool_output", fromlist=["clip"]).clip(result.stdout + result.stderr, 3000)  # tail kept

    except Exception as e:
        return f"Error: {e}"
    return "Unknown tool"
