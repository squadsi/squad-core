"""
v2/hooks.py — Post-Edit Hook System

Runs automatic actions after file edits during execution.
Hooks are defined per file extension — detected from vibe files or defaults.

Hook types:
- lint: format/lint the file after edit
- typecheck: verify types after edit
- build: verify build after edit (already in _build_context)

Hooks run INSIDE _exec_tool — they're part of the tool response.
If a hook fails, the error is returned to Claude to fix.
"""

import os
from typing import Optional

from workspace.safe_subprocess import safe_run

# Default hooks per file extension
# Each hook: (command_template, description)
# {file} is replaced with the edited file path
DEFAULT_HOOKS = {
    ".py": {
        "lint": ("python -m py_compile {file}", "Python syntax check"),
    },
    ".ts": {
        "lint": ("npx tsc --noEmit --pretty false 2>&1 | head -20", "TypeScript type check"),
    },
    ".js": {
        "lint": ("node --check {file}", "JavaScript syntax check"),
    },
    ".cs": {
        # C# doesn't have per-file lint — build check handles it
    },
    ".html": {
        # HTML templates — no lint needed
    },
    ".css": {},
    ".scss": {},
    ".json": {
        "lint": ("python -m json.tool {file} > /dev/null", "JSON syntax check"),
    },
}

# Custom hooks loaded from vibe files at runtime
_custom_hooks = {}


def load_hooks_from_context(claude_ctx: str):
    """
    Parse custom hooks from CLAUDE.md Development Environment section.
    Looks for a ## Hooks section with format:
        | Extension | Hook | Command |
    """
    global _custom_hooks
    # For now, use defaults — custom hooks from vibe files is a future enhancement
    _custom_hooks = {}


def run_post_edit_hook(file_path: str, cwd: str) -> Optional[str]:
    """
    Run post-edit hook for a file.
    Returns error string if hook fails, None if OK or no hook.
    """
    ext = os.path.splitext(file_path)[1].lower()

    # Check custom hooks first, then defaults
    hooks = _custom_hooks.get(ext) or DEFAULT_HOOKS.get(ext, {})

    if not hooks:
        return None

    lint_hook = hooks.get("lint")
    if not lint_hook:
        return None

    cmd_template, description = lint_hook
    # Sanitize file path to prevent shell injection
    import shlex
    safe_path = shlex.quote(file_path)
    cmd = cmd_template.replace("{file}", safe_path)

    try:
        result = safe_run(cmd, shell=True, cwd=cwd, deadline_seconds=300)
        if not result.ok:
            err = (result.stderr or result.stdout or result.error)[:500]
            return f"[{description}] FAILED:\n{err}"
        return None
    except Exception:
        return None  # Don't block on hook errors
