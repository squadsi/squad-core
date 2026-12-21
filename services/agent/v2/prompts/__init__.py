"""
v2/prompts — Prompts as Data

All prompts are markdown files, loaded and formatted at runtime.
No more scattered string templates across the codebase.

Usage:
    from v2.prompts import get_prompt, format_prompt

    # Get raw prompt
    prompt = get_prompt("analysis")

    # Format with variables
    formatted = format_prompt("analysis", {
        "project_name": "Website",
        "repos": "website",
        "context": "...",
        "task": "fix the bug",
        "tool_budget": 12,
    })
"""

import re
from pathlib import Path

PROMPTS_DIR = Path(__file__).parent


def get_prompt(name: str, tenant_id: str = "") -> str:
    """
    Load a prompt template by name.
    If tenant has a prompt_variants setting, loads the variant instead.

    Example: tenant setting {"prompt_variants": {"analysis": "analysis_v2"}}
    → loads analysis_v2.md instead of analysis.md

    Falls back to default if variant doesn't exist.

    Args:
        name: Prompt name (without .md extension)
        tenant_id: Optional tenant ID for variant lookup

    Returns:
        Raw prompt template with {placeholders}
    """
    # Check for tenant-specific variant
    variant_name = name
    if tenant_id:
        try:
            import db
            with db.get_cursor() as cur:
                cur.execute("SELECT settings FROM tenants WHERE id = %s", (tenant_id,))
                row = cur.fetchone()
                if row:
                    settings = row.get("settings") or {}
                    variants = settings.get("prompt_variants") or {}
                    if name in variants:
                        variant_name = variants[name]
                        print(f"[prompts] Tenant {tenant_id[:8]} using variant '{variant_name}' for '{name}'", flush=True)
        except Exception:
            pass

    # Try variant first, then default
    path = PROMPTS_DIR / f"{variant_name}.md"
    if not path.exists() and variant_name != name:
        print(f"[prompts] Variant '{variant_name}.md' not found, falling back to '{name}.md'", flush=True)
        path = PROMPTS_DIR / f"{name}.md"
    if not path.exists():
        raise FileNotFoundError(f"Prompt not found: {name}")
    return path.read_text(encoding="utf-8")


def format_prompt(name: str, variables: dict, tenant_id: str = "") -> str:
    """
    Load and format a prompt with variables.

    Args:
        name: Prompt name (without .md extension)
        variables: Dict of variable values
        tenant_id: Optional tenant ID for variant lookup

    Returns:
        Formatted prompt string
    """
    template = get_prompt(name, tenant_id)

    # Replace {variable} with values
    def replace(match):
        var_name = match.group(1)
        if var_name in variables:
            return str(variables[var_name])
        return match.group(0)  # Keep original if not found

    return re.sub(r'\{(\w+)\}', replace, template)


def list_prompts() -> list[str]:
    """List all available prompts."""
    return [p.stem for p in PROMPTS_DIR.glob("*.md")]


# Convenience functions for common prompts
def analysis_prompt(
    project_name: str,
    repos: str,
    context: str,
    task: str,
    tool_budget: int = 12,
) -> str:
    """Build an analysis prompt."""
    return format_prompt("analysis", {
        "project_name": project_name,
        "repos": repos,
        "context": context,
        "task": task,
        "tool_budget": tool_budget,
    })


def cross_project_analysis_prompt(
    project_name: str,
    repos: str,
    other_projects: str,
    context: str,
    task: str,
) -> str:
    """Build a cross-project analysis prompt."""
    return format_prompt("cross_project_analysis", {
        "project_name": project_name,
        "repos": repos,
        "other_projects": other_projects,
        "context": context,
        "task": task,
    })
